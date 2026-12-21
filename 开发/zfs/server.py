# -*- coding: utf-8 -*-
"""ZerolFS 3.x 启动入口：一个进程、一个事件循环、两个 Uvicorn（公网 / 控制台）。

· 公网：IPv6 双栈监听；有证书时同一端口按首字节嗅探分流 HTTP / HTTPS；
         公网映射内核（ZerolSTUN）给出端口后动态追加一个 IPv6 镜像监听。
· 控制台：127.0.0.1:<admin_port>，永不启用 TLS。
· 托盘与生命周期语义沿用上一代：关窗口/关一起看不结束服务，托盘退出才停服。
"""
import asyncio
import os
import shutil
import socket
import ssl
import sys
import threading
import time
import traceback

import uvicorn

import zerolfs as E
from . import util as U
from . import web_admin
from . import web_public


class SniffServer(uvicorn.Server):
    """接管已绑定的监听 socket；有 TLS 证书时按首字节 0x16 自动区分 HTTP / HTTPS。"""

    def __init__(self, config, lsock, ssl_ctx=None):
        super().__init__(config)
        self._lsock = lsock
        self._ssl_ctx = ssl_ctx
        self._accept_task = None
        self._handlers = set()

    async def startup(self, sockets=None):
        await self.lifespan.startup()
        if self.lifespan.should_exit:
            raise SystemExit(3)
        config = self.config
        loop = asyncio.get_running_loop()

        def factory():
            return config.http_protocol_class(
                config=config,
                server_state=self.server_state,
                app_state=self.lifespan.state,
                _loop=loop,
            )

        self.servers = []
        self.started = True
        self._accept_task = loop.create_task(self._accept_loop(loop, factory))

    def _peek(self, conn):
        conn.settimeout(8)
        head = conn.recv(1, socket.MSG_PEEK)
        conn.settimeout(None)
        return head

    async def _handle_conn(self, loop, factory, conn, addr):
        try:
            head = await loop.run_in_executor(None, self._peek, conn)
            ctx = self._ssl_ctx if head[:1] == b"\x16" else None
            await loop.connect_accepted_socket(
                factory, conn, ssl=ctx,
                ssl_handshake_timeout=10 if ctx else None)
        except Exception:
            try:
                conn.close()
            except OSError:
                pass

    async def _accept_loop(self, loop, factory):
        while not self.should_exit:
            try:
                conn, addr = await loop.sock_accept(self._lsock)
            except asyncio.CancelledError:
                break
            except OSError:
                if self.should_exit:
                    break
                await asyncio.sleep(0.05)
                continue
            loop.create_task(self._handle_conn(loop, factory, conn, addr))

    async def shutdown(self, sockets=None):
        if self._accept_task is not None:
            self._accept_task.cancel()
            try:
                await self._accept_task
            except BaseException:
                pass
            self._accept_task = None
        try:
            self._lsock.close()
        except OSError:
            pass
        await super().shutdown(sockets=None)


def _bind_exclusive(port: int, host: str = "127.0.0.1", ipv6: bool = False,
                    dual: bool = False) -> socket.socket:
    """排他绑定监听 socket；给刚退出的旧实例留一点 TIME_WAIT 释放时间。"""
    last = None
    for attempt in range(6):
        s = None
        try:
            if ipv6:
                s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                if os.name == "nt":
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except (AttributeError, OSError):
                        pass
                if dual:
                    try:
                        s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
                    except OSError:
                        pass
                s.bind(("::", port))
            else:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                if os.name == "nt":
                    try:
                        s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                    except (AttributeError, OSError):
                        pass
                s.bind((host, port))
            s.listen(2048)
            s.setblocking(False)
            return s
        except OSError as exc:
            last = exc
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
            if attempt < 5:
                time.sleep(0.5)
    raise last


class Runtime:
    def __init__(self, eng):
        self.app = eng
        self.loop = None
        self.pub_app = None
        self.adm_app = None
        self.ssl_ctx = None
        self.pub_server = None
        self.adm_server = None
        self.mirror_server = None
        self.mirror_task = None
        self.mirror_port = 0
        self.mirror_lock = threading.Lock()
        self._pub_task = None
        self._adm_task = None

    def _cfg(self, asgi_app, port):
        return uvicorn.Config(
            asgi_app, host="0.0.0.0", port=port,
            log_level="warning", access_log=False, lifespan="on",
            timeout_keep_alive=30,
        )

    async def start_servers(self, pub_sock, adm_sock):
        self.pub_server = SniffServer(self._cfg(self.pub_app, self.app.port),
                                      pub_sock, self.ssl_ctx)
        self._pub_task = asyncio.create_task(self.pub_server.serve())
        self.adm_server = SniffServer(self._cfg(self.adm_app, self.app.admin_port),
                                      adm_sock, None)
        self._adm_task = asyncio.create_task(self.adm_server.serve())

    async def _start_mirror(self, sock):
        srv = SniffServer(self._cfg(self.pub_app, self.mirror_port), sock, self.ssl_ctx)
        self.mirror_server = srv
        self.mirror_task = asyncio.create_task(srv.serve())

    async def _stop_mirror(self):
        srv, task = self.mirror_server, self.mirror_task
        self.mirror_server = None
        self.mirror_task = None
        if srv is None:
            return
        srv.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=4)
            except Exception:
                task.cancel()

    def mirror(self, port: int):
        """双栈镜像：让 IPv6 也跟着公网映射端口监听（和旧版 _mirror 同语义）。"""
        with self.mirror_lock:
            if port == self.mirror_port:
                return
            loop = self.loop
            if loop is None:
                return
            if self.mirror_server is not None:
                try:
                    asyncio.run_coroutine_threadsafe(self._stop_mirror(), loop).result(timeout=6)
                except Exception:
                    pass
                self.mirror_port = 0
                E.log("双栈已关闭镜像端口")
            if not port:
                return
            try:
                sock = _bind_exclusive(port, ipv6=True, dual=True)
            except OSError as exc:
                E.log(f"双栈端口 {port} 打不开：{exc}")
                return
            self.mirror_port = port
            try:
                asyncio.run_coroutine_threadsafe(self._start_mirror(sock), loop).result(timeout=10)
            except Exception as exc:
                E.log(f"双栈端口 {port} 启动失败：{exc}")
                try:
                    sock.close()
                except OSError:
                    pass
                self.mirror_port = 0
                return
            E.log(f"双栈已同步：IPv6 也在 {port} 端口（与 ZerolSTUN 一致）")

    async def stop_one(self, which: str):
        srv = self.pub_server if which == "pub" else self.adm_server
        task = self._pub_task if which == "pub" else self._adm_task
        if srv is None:
            return
        srv.should_exit = True
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=4)
            except Exception:
                task.cancel()

    def make_handle(self, which: str):
        rt = self

        class _Handle:
            def shutdown(self):
                loop = rt.loop
                if loop is None:
                    return
                try:
                    asyncio.run_coroutine_threadsafe(rt.stop_one(which), loop).result(timeout=5)
                except Exception:
                    pass

            def server_close(self):
                pass
        return _Handle()


def _make_ssl_ctx():
    crt = E.TLS_DIR / "cert.pem"
    key = E.TLS_DIR / "key.pem"
    if not (crt.is_file() and key.is_file()):
        return None
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            ctx.set_alpn_protocols(["http/1.1"])
        except NotImplementedError:
            pass
        ctx.load_cert_chain(str(crt), str(key))
    except (ssl.SSLError, OSError) as exc:
        E.log("TLS 证书加载失败，本次继续用明文：%s" % exc)
        return None
    E.log("HTTPS 已启用（同一端口同时接受 http 与 https）")
    return ctx


def run(eng=None):
    """启动整个服务（阻塞）。参数仅测试时传入已构造的 App。"""
    app = eng if eng is not None else E.App(E.load_config())
    admin_url = f"http://127.0.0.1:{app.admin_port}/"
    E.log(f"ZerolFS v{U.APP_VERSION} 启动")

    if app.already_running():
        E.log("已有实例在运行，直接打开控制台")
        if not os.environ.get("ZEROLFS_NO_BROWSER"):
            E.open_console(admin_url)
        return

    # pid 文件排他创建当门闩：快速连点双击时第二个进程必然撞锁
    try:
        if E.PID_PATH.exists():
            old_pid = int(E.PID_PATH.read_text(encoding="utf-8").strip())
            if old_pid != os.getpid() and app._pid_alive(old_pid):
                E.log(f"检测到已有实例进程（PID {old_pid}），直接退出")
                if not os.environ.get("ZEROLFS_NO_BROWSER"):
                    E.open_console(admin_url)
                return
            E.PID_PATH.unlink(missing_ok=True)
    except (OSError, ValueError):
        E.PID_PATH.unlink(missing_ok=True)
    try:
        with open(E.PID_PATH, "x", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except FileExistsError:
        E.log("pid 文件已被新实例占用，直接退出")
        return

    # 确认自己是唯一实例后才做启动清理
    try:
        shutil.rmtree(app._hls_workdir(), ignore_errors=True)
    except Exception:
        pass
    app._clean_stale_uploads()

    E.PublicHandler.app = app
    E.AdminHandler.app = app
    E.AdminHandler.token = app.admin_token

    rt = Runtime(app)
    rt.ssl_ctx = _make_ssl_ctx()
    rt.pub_app = web_public.create_public_app(app)
    rt.adm_app = web_admin.create_admin_app(app, app.admin_token)

    # 公网口：IPv6 双栈，失败回退仅 IPv4
    try:
        pub_sock = _bind_exclusive(app.port, ipv6=True, dual=True)
    except OSError as exc:
        E.log(f"IPv6 双栈监听失败（{exc}），尝试仅 IPv4……")
        try:
            pub_sock = _bind_exclusive(app.port, host="0.0.0.0", ipv6=False)
            E.log("已以仅 IPv4 模式监听（分享链接里的 IPv6 地址不可用）")
        except OSError as exc2:
            app._startup_fail(
                f"公网端口 {app.port} 无法监听：{exc2}\n\n"
                f"多半是被别的程序占用了。可以在命令行执行：\n"
                f"  netstat -ano | findstr :{app.port}\n"
                f"找到占用进程并结束它，或修改 config.json 的 port 后重启。")
            E.PID_PATH.unlink(missing_ok=True)
            return
    try:
        adm_sock = _bind_exclusive(app.admin_port, host="127.0.0.1", ipv6=False)
    except OSError as exc:
        app._startup_fail(
            f"控制台端口 {app.admin_port} 无法监听：{exc}\n\n"
            f"多半是被别的程序占用了，或上一次的 ZerolFS 还没退干净。"
            f"可以修改 config.json 的 admin_port 后重启。")
        try:
            pub_sock.close()
        except OSError:
            pass
        E.PID_PATH.unlink(missing_ok=True)
        return

    try:
        E.PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    try:
        (E.DATA_DIR / "runtime.json").write_text(
            __import__("json").dumps({"pid": os.getpid(), "port": app.port,
                                      "admin_port": app.admin_port}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass

    # 事件循环线程
    def _loop_thread():
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        rt.loop = loop
        try:
            loop.run_forever()
        except Exception:
            E.log("事件循环异常：\n" + traceback.format_exc())

    lt = threading.Thread(target=_loop_thread, daemon=True)
    lt.start()
    deadline = time.time() + 5
    while rt.loop is None and time.time() < deadline:
        time.sleep(0.02)
    fut = asyncio.run_coroutine_threadsafe(rt.start_servers(pub_sock, adm_sock), rt.loop)
    try:
        fut.result(timeout=15)
    except Exception:
        app._startup_fail("FastAPI 服务启动失败：\n" + traceback.format_exc())
        try:
            pub_sock.close()
            adm_sock.close()
        except OSError:
            pass
        E.PID_PATH.unlink(missing_ok=True)
        return

    app._adm = rt.make_handle("adm")
    app._pub = rt.make_handle("pub")
    app._mirror = rt.mirror

    def _cur_outer_port():
        o = app.natter.outer_url()
        if not o:
            return 0
        try:
            from urllib.parse import urlsplit
            return urlsplit(o).port or 0
        except ValueError:
            return 0
    app._cur_outer_port = _cur_outer_port

    threading.Thread(target=app._addr_watcher, daemon=True).start()

    if E.as_bool((app.cfg.get("natter") or {}).get("autostart"), True):
        def _auto_natter():
            time.sleep(4)
            try:
                ok, msg = app.natter.start()
                E.log(f"ZerolSTUN 自动启动：{'成功' if ok else '失败（' + str(msg) + '）'}")
            except Exception as exc:
                E.log(f"ZerolSTUN 自动启动出错：{exc}")
        threading.Thread(target=_auto_natter, daemon=True).start()
    if E.as_bool(app.cfg.get("dual_stack"), True):
        app.natter.on_outer = rt.mirror
        p0 = _cur_outer_port()
        if p0:
            threading.Thread(target=lambda: rt.mirror(p0), daemon=True).start()
    try:
        app.ddns = E.Ddns(app)
        app.ddns.start()
    except Exception as exc:
        app.ddns = None
        E.log("DDNS 启动失败：%s" % exc)

    threading.Thread(target=app._hls_janitor, daemon=True).start()

    # 一起看状态通知（默认关闭；配置齐全时启动心跳线程）
    try:
        app.watch_notify.start()
    except Exception as exc:
        E.log("一起看状态通知启动失败：%s" % type(exc).__name__)

    E.log("=" * 50)
    E.log(f"{app.cfg.get('site_title') or '文件站'} 已启动")
    E.log(f"分享目录 {app.root}")
    for b in app.bases():
        E.log(f"访问地址 {b}" + (f"?k={E.quote(app.session_code)}" if app.session_code else ""))
    E.log(f"控制台 {admin_url}")
    if app.open_access:
        E.log("注意：open_access 已开启，任何拿到地址的人都能访问")
    E.log("=" * 50)

    if not os.environ.get("ZEROLFS_NO_BROWSER"):
        E.open_console(admin_url)

    if not app._run_tray(admin_url):
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
    # 托盘正常退出路径会走 app.shutdown（内部 os._exit）；这里只做代码兜底
    try:
        app.shutdown()
    except Exception:
        pass


def main():
    if os.name == "nt":
        try:
            sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
        except Exception:
            pass
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if len(sys.argv) > 1 and str(sys.argv[1]).startswith("--precache"):
        sys.exit(E._precache_cli(sys.argv[1:]))
    sys.excepthook = E._excepthook
    try:
        threading.excepthook = E._thread_excepthook
    except Exception:
        pass
    try:
        run()
    except E.StartupError as exc:
        E.log(f"启动失败：{exc}")
        E._show_error(str(exc))
    except SystemExit:
        raise
    except Exception:
        text = traceback.format_exc()
        E.log("启动/运行异常：\n" + text)
        E._show_error("ZerolFS 启动失败，详情见 logs\\zerolfs.log：\n\n" + text[-1500:])
