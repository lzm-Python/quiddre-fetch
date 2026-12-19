# Quiddre Fetch

存储卡数据取回工具。相机卡或内存卡读不出、照片丢了，先把整张卡只读克隆成镜像，再从镜像里把照片、视频捞出来。全程只读，不往卡里写任何东西。

## 四步

1. **制作存储卡镜像** —— 按扇区只读克隆整张卡到 `.img`，坏块用 0 填位，保证后面扫描的位置偏移不乱。需要管理员权限（读物理扇区）。
2. **从镜像扫描恢复图片** —— 裸扫 JPEG 数据流，SOI 与 EOI 配对取回，视频帧里的画面也会单独拎出来。小于 320×240 的碎片丢弃。
3. **从镜像提取 AVI 视频** —— 按 RIFF 头里写的长度整段取回。
4. **照片筛选** —— 两套阈值挑能用的照片，复制到新目录，源文件不动。

筛选阈值：

- 严格：宽 ≥ 1600 且 高 ≥ 1200，或 文件 ≥ 1MB
- 放宽：宽 ≥ 1024 且 高 ≥ 768，或 文件 ≥ 300KB

## 界面

顶部四个节点就是四步，点节点直接跳；左栏选路径和那一个按钮，右栏四格统计，底部整条运行日志。右上角可切浅色/深色，选择会记住。

## 两个版本

| 文件 | 大小 | 说明 |
| --- | --- | --- |
| Quiddre-Fetch.exe | 29MB | 带逐张解码校验（Pillow），判定更准 |
| Quiddre-Fetch-Lite.exe | 11MB | 只看文件头和宽高，速度快 |

## 从源码跑

```
python quiddre_fetch.py
python quiddre_fetch.py --selftest   # 造一张假镜像跑一遍全流程
```

打包：双击 `build.bat`，或

```
python -m PyInstaller --noconfirm --onefile --windowed --uac-admin --icon quiddre_fetch.ico --add-data "quiddre_fetch.ico;." --add-data "quiddre_fetch_48.png;." --name "Quiddre-Fetch" quiddre_fetch.py
```

## 注意

- 镜像和整张卡一样大，硬盘留够空间，用完可删。
- 恢复出来的东西一律存电脑硬盘，别存回原卡。
- 照片视频确认都在电脑上了，再格式化卡继续用。

---

© 2026 Quiddre (LZM). All Rights Reserved. 30 年不闭源。
