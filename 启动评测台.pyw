import ctypes
import sys

try:
    import server

    sys.argv = [sys.argv[0], "--open"]
    server.main()
except Exception as error:
    ctypes.windll.user32.MessageBoxW(None, str(error), "AI Bench 启动失败", 0x10)
