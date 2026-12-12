把 Camoufox 的 Linux 浏览器包（camoufox-lin.zip，约 1.29GB）放到这个目录，
构建镜像时就会走"离线预置"分支，不再从 GitHub 下载：

    docker compose build backend

文件名必须是 camoufox-lin.zip。获取方式（任选）：
  1. 从 GitHub release 下：
     https://github.com/daijro/camoufox/releases/download/v158.0.1-beta.41/camoufox-158.0.1-beta.41-lin.x86_64.zip
  2. 或从本机 Windows 缓存拿不到 Linux 版，必须下 Linux 版（文件名含 -lin.）。

不放这个文件也能构建，只是会走在线下载分支，慢且受 GitHub 限流影响。
本文件与 .gitkeep 只是为了让目录存在于 git 与构建上下文里。
