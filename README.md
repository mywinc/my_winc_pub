# MyWinc · Windows 便携 SSH

[查看构建检查](https://github.com/mywinc/my_winc_pub/actions/workflows/verify.yml)

这里记录 MyWinc Windows 便携 SSH 的构建与兼容性检查。检查覆盖原生 OpenSSH、WPF 设置窗口和中继程序，包括公钥导入、加密密钥生成、前台启停，以及临时 Windows 普通用户分别通过密钥和密码登录，并用 SFTP 校验文件往返。

仅维护者能从主分支手动发起验证。运行器通过 GitHub 临时链接读取指定提交的归档，核对提交号和完整 Git 文件树，再执行检查。运行器内的临时 ZIP、界面截图和原始构建日志不会作为附件发布。此仓目前不提供软件下载。
