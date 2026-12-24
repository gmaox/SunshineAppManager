# Sunshine App Manager

<details>
<summary>
English README
</summary>

One-click import of all application and game shortcuts in the working directory into Sunshine, with automatic metadata and cover artwork handling.

https://discord.gg/ZZBwvfht3
## Interface Preview

<img width="1251" height="625" alt="image" src="https://github.com/user-attachments/assets/8cc22480-fb0f-4102-a83a-d4e33648a7ac" />

Example:

![Screenshot 2025-01-11 004411](https://github.com/user-attachments/assets/d36d32de-b27f-4536-9e73-0547b5129462)

The source code is available in the `dev` branch. Usage and distribution must comply with the GPLv3 license.

## Related Open-Source Projects

- Import Playnite games into Sunshine: https://github.com/MichaelMKenny/SunshineAppExport
- Special thanks to Python SteamGridDB: https://github.com/ZebcoWeb/python-steamgriddb/tree/main
- UI/UX interaction inspired by Steam ROM Manager: https://github.com/SteamGridDB/steam-rom-manager

<!-- Install under Python 3.8:
C:/Users/86150/AppData/Local/Programs/Python/Python38/python.exe -m pip install -U git+https://github.com/ZebcoWeb/python-steamgriddb.git
-->

---

## Other Projects

My custom game launcher frontend: Simplenite

https://github.com/gmaox/Simplenite

This frontend is tightly integrated with SunshineAppManager, meaning games added through SunshineAppManager can be launched directly from Simplenite for local (non-streaming) gameplay.
<!--[蓝奏云下载链接](https://wwse.lanzoub.com/b00uymuaha) 密码:9cj7-->

---

END

---

</details>

将工作目录所有快捷方式一键导入到sunshine应用程序并自动处理封面<p>

界面一览：

<img width="1116" height="638" alt="image" src="https://github.com/user-attachments/assets/ae1f1bbf-9106-4c2e-8e81-743a7ca7c9cb" />

效果如下：
![屏幕截图 2025-01-11 004411](https://github.com/user-attachments/assets/d36d32de-b27f-4536-9e73-0547b5129462)

<hr>

# 开发环境构建

1.[下载python3.8.5-64bit](https://www.python.org/ftp/python/3.8.5/python-3.8.5-amd64.exe) 并安装（勾选PATH）

2.在终端输入如下指令安装依赖：

 ` pip install PyQt5 Pillow pywin32 psutil icoextract colorthief requests-i https://pypi.tuna.tsinghua.edu.cn/simple ` 

3.下载dev分支中的.py文件运行即可

代码位于dev分支，使用需遵循GPLv3

<hr>
<p>相关开源项目
<p>-将playnite游戏导入到sunshine：https://github.com/MichaelMKenny/SunshineAppExport
<p>-致谢Python-steamgriddb：https://github.com/ZebcoWeb/python-steamgriddb/tree/main
<p>-界面交互参考致谢Steam ROM Manager：https://github.com/SteamGridDB/steam-rom-manager
<!--在py3.8中安装并使用C:/Users/86150/AppData/Local/Programs/Python/Python38/python.exe -m pip install -U git+https://github.com/ZebcoWeb/python-steamgriddb.git-->
<hr>

**SunshineAppManager之外的东西**
  
  我的自制游戏前端：[Simplenite](https://github.com/gmaox/Simplenite)<p>
  这个游戏前端和SunshineAppManager强绑定，也就是说添加的游戏可直接在我的前端里启动-在非串流时使用～（simplenite中自带SunshineAppManager，不用分别安装）
  
