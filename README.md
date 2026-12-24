# MyWinc 桌面版

[查看发布版本](https://github.com/mywinc/my_winc_pub/releases) · [查看 Windows 构建检查](https://github.com/mywinc/my_winc_pub/actions/workflows/verify.yml)

MyWinc 桌面版的「查看更新」打开本仓库的 Releases 页面。当前尚未发布可下载的软件包。

维护者可以在主分支手动选择一组检查。

| 检查 | 覆盖范围 |
| --- | --- |
| `desktop-settings` | 编辑器设置入口、字体选择和保存、主题、更新链接、中英文界面 |
| `windows-ssh` | 便携 OpenSSH、WPF 窗口和中继程序。使用临时普通用户分别测试密钥登录、密码登录及 SFTP 文件往返 |

运行器通过 GitHub 临时链接读取指定提交，核对提交号和完整 Git 文件树。检查不会发布软件包、截图或原始测试日志。
