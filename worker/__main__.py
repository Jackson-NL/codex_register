# 使 `python -m worker` 可执行(Go 网关以该命令拉起 worker 进程)。
from .main import main

if __name__ == "__main__":
    main()
