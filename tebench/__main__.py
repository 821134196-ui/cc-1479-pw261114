"""支持 ``python3 -m tebench`` 方式运行。"""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
