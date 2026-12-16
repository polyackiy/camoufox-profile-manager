# 交接：配置文件里下载的文件自动保存到「下载」文件夹

- 状态：进行中
- 最后更新：2026-12-15 15:08 (Asia/Shanghai)

## 目标（用户原话）
用 harkpc 连接我的电脑，改 L:\C\Github\camoufox-profile-manager（修复：在启动的配置文件里下载文件后找不到文件，准备向上游 polyackiy/camoufox-profile-manager 提 issue + PR）

## 约束和用户偏好
- 用户不会写代码，用中文沟通。走 Superpowers 流程。
- Git 提交只用用户本机 git config 身份（已设置），不加 Co-authored-by / AI 署名。
- origin = 用户 fork https://github.com/Rczlin/camoufox-profile-manager ；上游 polyackiy/camoufox-profile-manager。
- push、发 issue/PR 是公开操作：先把文字给用户看，用户同意后再做。

## 路径
- 设计：docs/superpowers/specs/2026-12-15-save-browser-downloads-design.md（用户 2026-12-15 14:41 回复「可以」批准）
- 计划：docs/superpowers/plans/2026-12-15-save-browser-downloads.md
- ledger：.superpowers/sdd/2026-12-15-save-browser-downloads/progress.md
- 分支：fix/save-browser-downloads（从 main 3077844 拉出）

## 关键决定
- 新模块 src/camoufox_pm/core/browser_downloads.py（DownloadSaver），browser_session.py 在 launch() 里 attach，_terminate() 里 aclose()。
- 不加界面设置（PR 越小越容易合并）。

## 已完成
- Task 1 + Task 2 代码与测试完成（未提交）。
- uv run ruff check src tests：通过；ruff format --check：通过；mypy --platform linux src/camoufox_pm：通过（Windows 上 mypy 有 23 个既有错误如 os.geteuid，与本改动无关，CI 是 Linux）。
- pytest tests/unit/test_browser_session.py tests/unit/test_browser_downloads.py：72 passed。

- 全量单元测试（Windows）：25 failed / 2242 passed。其中 test_browser_input_methods 的 1 个失败是本改动造成（假 context 是 object()，没有 .on），已修：launch() 里 attach 失败只记警告不阻止启动。其余失败在去掉本改动后同样失败（Windows ACL 错误 5、os.getuid、路径分隔符、时区），与本改动无关。
- 修复后：ruff check / format 通过；test_browser_input_methods + test_browser_downloads + test_browser_session：86 passed，6 errors（os.getuid，Windows 既有）。

## 坑
- hark-pc 的 read ":raw" 会截断大文件，不要读 raw 再 write 回去（曾把 test_browser_session.py 截掉 709 行，已 git checkout 恢复）。改大文件用 edit 或在 PC 上跑 python 脚本（L:\C\a\patch_*.py）。
- 工作区文件是 CRLF。

## 后台任务
- bg_2：uv run pytest -m "not browser" -q -W error::ResourceWarning -W error::pytest.PytestUnraisableExceptionWarning -p no:cacheprovider（cwd 仓库根）

## 下一步
1. （已完成）全量测试核对。
2. git add src/camoufox_pm/core/browser_downloads.py src/camoufox_pm/core/browser_session.py tests/unit/test_browser_downloads.py tests/unit/test_browser_session.py CHANGELOG.md docs/superpowers ；git commit -m "fix: save profile downloads to the Downloads folder"
3. git log -1 --format=fuller 自查无 AI 字样。
4. 起草英文 issue 和 PR 文字给用户确认，再 push / 提交。
