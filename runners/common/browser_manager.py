def build_cdp_browser_command(
    executable,
    host: str,
    port: int,
    profile_dir,
    initial_url: str,
) -> list[str]:
    """构造可供 Octo 接管的普通系统浏览器启动命令。

    只加入本机 CDP、独立资料目录和初始页面所需参数；明确不使用
    ``--no-sandbox`` 或 ``--enable-automation``。
    """
    return [
        str(executable),
        f"--remote-debugging-address={host}",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={profile_dir}",
        "--new-window",
        initial_url,
    ]


async def restore_browser_window(
    page,
    width: int = 1440,
    height: int = 900,
    left: int = 50,
    top: int = 30,
) -> bool:
    """
    通过 Chrome DevTools Protocol 恢复并调整浏览器窗口大小。

    返回：
        True：调整成功；
        False：调整失败，但不会中断网核流程。
    """
    try:
        session = await page.context.new_cdp_session(page)

        window_info = await session.send("Browser.getWindowForTarget")
        window_id = window_info["windowId"]

        await session.send(
            "Browser.setWindowBounds",
            {
                "windowId": window_id,
                "bounds": {
                    "windowState": "normal",
                    "width": width,
                    "height": height,
                    "left": left,
                    "top": top,
                },
            },
        )

        return True

    except Exception as exc:
        print(f"恢复窗口大小失败：{exc}")
        return False


async def maximize_browser_window(page) -> bool:
    """将当前 Chromium 系浏览器窗口最大化，保留浏览器工具栏。

    证据截图需要同时显示网页、地址栏和系统菜单栏。这里使用
    ``windowState=maximized``，而不是会隐藏浏览器工具栏的 kiosk 模式。
    调整失败不会直接改变业务结果，由调用方决定是否降级或留痕。
    """
    try:
        session = await page.context.new_cdp_session(page)
        window_info = await session.send("Browser.getWindowForTarget")
        await session.send(
            "Browser.setWindowBounds",
            {
                "windowId": window_info["windowId"],
                "bounds": {"windowState": "maximized"},
            },
        )
        return True
    except Exception as exc:
        print(f"最大化浏览器窗口失败：{exc}")
        return False
