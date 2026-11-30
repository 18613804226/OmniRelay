#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""quickrelay 的命令行入口。

默认（无参数或 --ui）打开图形界面；--server 走无界面中继；其余 --selftest /
--probe / --handshake 等探针参数照旧。运行时主体在 qr_runtime.py，界面在
qr_ui.py，凭据/续期在 qr_auth.py。
"""

import sys

from qr_runtime import main as server_main


def _gui_main():
    try:
        import qr_ui
    except Exception as e:
        print('图形界面不可用：%s' % e)
        print('改用命令行模式：python quick_proxy.py --server')
        server_main()
        return
    qr_ui.main()


if __name__ == '__main__':
    args = sys.argv[1:]
    if args and args[0] in ('--version', '-V'):
        import qr_common
        print('%s %s' % (qr_common.APP_NAME, qr_common.APP_VERSION))
        sys.exit(0)
    if not args or args[0] in ('--ui', '-u'):
        _gui_main()
    else:
        server_main()