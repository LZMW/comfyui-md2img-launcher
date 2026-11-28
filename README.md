# 出图启动器 · MD → ComfyUI + Qwen-Image 2.1

> 一个文件夹，里面放 Markdown 提示词，双击跑一下，就批量出图。
> 参数（生图还是编辑图、用哪些参考图、多大、几张、种子）全部写在 md 的 YAML 头部里 —— **文件本身就是一份可复用的任务单**。

为「不想每次都在 ComfyUI 里连节点」的日常出图场景写的：批量化、可复现、双击即用。
单文件 Python（纯标准库，零依赖）+ 一个纯 ASCII 的 `.bat`。

```
════════════════════════════════════════════════
  ComfyUI 提示词出图启动器 · Qwen-Image 2.1
  后端：未启动      出图会自动拉起，也可以先选 2 手动启动
════════════════════════════════════════════════
   1) 出图 —— 选文件夹 → 读 md 提示词 → 出图
   2) 启动 ComfyUI
   3) 关闭 ComfyUI（释放显卡和内存）
   4) 查看状态
   5) 打开 ComfyUI 网页界面
   6) 打开输出文件夹
   0) 退出
```

## 特性

- **md 就是任务单**：YAML 头部写 `模式`/`尺寸`/`参考图`/`批量`/`种子`/`去审查`，不用每次在窗口里答
- **生图 / 编辑图两种模式**：编辑图用参考图的构图和尺寸重绘（`TextEncodeQwenImage21` 的 latent 输出），生图按指定尺寸从零画
- **后端自动起停**：菜单里显式「启动 / 关闭 / 看状态」，出完可选关掉释放显存
- **批量串行**：一个目录递归扫、全部跑完，或按序号挑几个
- **参考图路径直填**：支持拖拽、分号分隔多张，自动拷进 ComfyUI 的 `input` 目录
- **耗时预估**：菜单里每条尺寸标着实测耗时，估时模型按像素量超线性折算
- **零依赖**：不用 pip 装任何东西，KISS 到一个文件

## 环境要求

| 项 | 要求 |
|---|---|
| ComfyUI | **≥ v0.37**（`TextEncodeQwenImage21` 节点是那时合入的）|
| 模型 | `qwen_image_2.1_int8_convrot.safetensors`、`qwen3vl_8b_int8_convrot.safetensors`、`qwen_image_2.1_vae_bf16.safetensors` |
| 可选 | `qwen-image-2.1-uncensored-lora.safetensors`（去审查）|
| 硬件 | 开发基线 RTX 2080 Ti 22GB；22GB 以下显存不建议 1536×2048 |

> 量化选型说明：Turing（sm_75）没有 BF16/fp8 张量核心，唯一被硬件加速的是 **int8_convrot（W8A8）**。
> fp8 文本编码器在这类卡上会出现「跑通不报错但输出全图马赛克」，别用。

## 快速开始

1. 把 `md2img_launcher.py` 和 `出图启动器.bat` 放在**同一个文件夹**里。
2. 双击 `出图启动器.bat`，按菜单走。
3. 提示词参考 `示例提示词/` 里的三份（生图 / 生图横幅 / 编辑图）。

### 默认路径（本机部署值，可用环境变量改）

| 变量 | 默认 |
|---|---|
| `MD2IMG_SHARED_ROOT` | `L:\Comfy-Desktop\ComfyUI-Shared`（input / output / logs 的父目录）|
| `MD2IMG_COMFY_ROOT` | `L:\Comfy-Desktop\ComfyUI-Installs\ComfyUI\ComfyUI`（后端源码目录）|
| `MD2IMG_PYTHON` | `<MD2IMG_COMFY_ROOT>\.venv\Scripts\python.exe` |

命令行示例：

```bat
出图启动器.bat --status                      :: 后端在不在 + 显存/内存/PID
出图启动器.bat --start                       :: 只启动后端
出图启动器.bat --list --dir "D:\提示词"        :: 列出文件（带 YAML 摘要）
出图启动器.bat -y --dir "D:\p" --all --batch 2 --close-backend
出图启动器.bat --dry-run --dir "D:\p" --file a.md    :: 只打印工作流，不提交
```

全部参数见下文「命令行」。

## md 文件格式

```markdown
---
模式: 编辑图
参考图:
  - D:\refs\旗袍.png
种子: 888
批量: 1
---

正文提示词……
```

| 字段（中英文均可） | 取值 | 说明 |
|---|---|---|
| `模式` / `mode` | `生图` / `编辑图` | 生图按指定尺寸；编辑图跟随第一张参考图 |
| `尺寸` / `size` | `1536x2048` | 也可分开写 `宽:` / `高:` |
| `参考图` / `refs` | 路径列表 | `-` 分行；`参考图: []` 明确表示不要 |
| `批量` / `batch` | 1~50 | 这个文件出几张 |
| `种子` / `seed` | 整数 | 批量时第 n 张用 `seed+n-1` |
| `去审查` / `uncensored` | `true`/`false` | 挂去审查 LoRA |
| `前缀` / `prefix` | 文本 | 输出前缀，默认 md 文件名 |
| `步数` / `steps` | 整数 | 默认 25 |
| `参考图分辨率` / `ref_res` | 整数 | 参考图缩放面积，默认 1024 |

**优先级**：命令行显式参数 > md 头部 > 交互里选的默认值。

正文会自动清 markdown 符号（标题、强调、代码块、链接语法、表格线），并丢掉开头的 H1（文档标题不进提示词）。想原样提交加 `--raw-md`。

### 生图 vs 编辑图

| 模式 | latent | 尺寸 | 用在哪 |
|---|---|---|---|
| 生图 | `EmptySD3LatentImage` | 按你选/头部 | 从零画，参考图只当长相风格条件 |
| 编辑图 | `TextEncodeQwenImage21` 的 latent 输出 | **跟随第一张参考图** | 保留构图重绘：换背景/换衣/改光线 |

实测经验：想**保住构图**用编辑图；想**保住长相但换画风**用「生图 + 参考图」（编辑图模式下参考图的画风权重更高，拿插画当参考很难出真人感）。

## 命令行

| 参数 | 说明 |
|---|---|
| `--start` `--stop` `--status` | 只启动/关闭/看状态，然后退出（`--status` 未启动返回码 1）|
| `--dir` `--file` `--all` | 目录 / 单个文件 / 全部 |
| `--width` `--height` | 输出尺寸，自动取 16 的倍数，压过头部 |
| `--mode` | `生图` / `编辑图`，压过头部 |
| `--ref` | 参考图，可多次 |
| `--batch` `--seed` `--prefix` | 张数 / 固定种子 / 输出前缀 |
| `--steps` `--ref-res` | 步数 / 参考图缩放面积 |
| `--uncensored` | 挂去审查 LoRA |
| `--raw-md` `--max-chars` `--no-truncate` | 提示词处理 |
| `--timeout` | 单张等待上限（秒）|
| `--list` `--dry-run` | 列文件 / 只打印工作流 |
| `--keep-open` `--close-backend` `-y` | 收尾行为 / 全自动 |

## 性能参考（RTX 2080 Ti 22GB / 25 步）

| 尺寸 | 耗时 |
|---|---|
| 512×512 | 20 s |
| 1024×1024 | 68 s |
| 1536×2048 | 428 s |
| 2048×2048 | 约 12 min |

估时公式：`68 × (像素/1.048576M)^1.7 + 首张 20 + 32 × 参考图张数`
耗时随像素量**超线性**（注意力二次），建议先用 1024² 调提示词，定稿再上大图。
后端冷启动约 55 秒。

## 实现要点（踩过的坑）

1. **Autogrow 参考图必须用扁平键** `images.image_1`，写嵌套 dict 会「提交成功但参考图静默失效」。
2. **latent 用 `EmptySD3LatentImage`（16 通道）**，Qwen-Image 是 16 通道 latent，`EmptyLatentImage` 是 4 通道。
3. **cfg 固定 1.0**，此时负面提示无效。
4. **HTTP 用 `http.client`**：本机实测 urllib 对 `POST /prompt` 会挂死。
5. **后端启动必须带 `--input-directory`**，否则读默认目录 → 出图报 `Invalid image file`。
6. **bat 必须纯 ASCII + CRLF**：cmd 解析 UTF-8 多字节会错位，报 `'CHER' is not recognized` 这类鬼错。
7. **关后端按端口找 PID**（`netstat -ano` + `taskkill /T /F`），不要按进程名杀。
8. **种子**别用 `time.time()*1000`：同毫秒批量提交会撞车出重复图。

## 许可

MIT，见 `LICENSE`。
