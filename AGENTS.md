# 首席执行官 · Codex协作约定

项目类型：Python 后端 + 前端
本文件是 Codex 的项目说明。Codex 目前**没有** `.codexignore`，文件排除靠 `.gitignore` + 搜索工具遵守 ignore 规则。

## 源码范围（只需读这些）

`backend/`、`build_windows.py`、`desktop_launcher.py`、`index.html`、`installer.iss`

## 上下文预算（硬性）

- **只读与当前任务相关的文件**。不要通读整个仓库，不要递归 cat 大目录。
- 产物与数据一律不读：`build*/`、`dist*/`、`output/`、`artifacts/`、缓存、`data/`、
  `logs/`、`*.db*`、图片视频、`*.exe`、`*.min.js`。规则见 `.gitignore`（真相源 `.ignore`）。
- 确需看某个产物/样本时单独点名该文件，读完即止，不要列目录。
- 每个任务聚焦一个模块。**跨模块任务拆成多次会话**；长会话定期压缩上下文，或开新对话。
- 搜索优先用带 ignore 支持的工具；不要用 Bash 的 `grep -r` / `find` 扫全库。

## 命令

```bash
PY="C:/Users/Administrator/AppData/Local/Programs/Python/Python311/python.exe"
"$PY" backend/api_server.py    # 起本地服务
"$PY" -m unittest discover -s tests -p "test_*.py"    # 回归（如该目录测试均为 unittest）
"$PY" build_windows.py    # 打包（写 build/ dist/）
```

验证本机服务必须 `curl -s --noproxy '*' http://127.0.0.1:<端口>/...`（系统代理会劫持回环地址）。

## 项目特有约束

- `dist_skills/`、`microsoft_store_v1.0.9/` 是产物/发布包；`generated-images/` 是生成素材。

## 通用事实

- 一切配置以仓库内实际代码为准；本文件只写「不写就会错」的边界，不描述完整功能。
- 不要删除或移动产物目录：它们可能是已发布的构建结果或用户数据。
