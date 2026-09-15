上班时喜欢听歌，所以想整个不怎么影响工作的音频可视化放在屏幕边上，于是用ClaudeCode+Codex生成了一个

## 操作

- 每次打开都默认解锁、关闭鼠标穿透，即使旧配置中 `click_through` 为 `true`。
- 鼠标移入可视化窗口范围时显示浅色边框和淡色背景；静音时也可拖动整个区域。
- 按住左键拖动到合适位置，松开后自动保存坐标。
- 点击右上角「锁定」，隐藏边框并开启鼠标穿透，固定当前位置。
- 需要再移动时，在右下角系统托盘右键取消勾选「鼠标穿透（不阻挡操作）」。也可通过托盘退出。
- 下次打开会恢复上次位置并重新解锁。外接屏断开时，会把窗口移回可用屏幕。

位置保存在程序旁的 `config.json` 的 `window_position: [x, y]` 中；设为 `null` 可恢复按 `orientation` 定位。请将 EXE 和配置一起放在有写入权限的文件夹中。

## 从源码运行

```powershell
python -m pip install -r requirements.txt
python visualizer.py
```

## 检查

```powershell
python -m unittest discover -s tests -v
```
