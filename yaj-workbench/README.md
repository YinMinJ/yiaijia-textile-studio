# 宜爱家 · 唯品会家纺工作台

工作台支持商品建档、编码和定价、主图与详情页设计、文案及图片违禁词检查、上架表和定价表导出。此目录是独立的 Flask 应用，可单独启动。浏览器采集扩展见 [browser_collector](./browser_collector/)。

## 本地启动

在仓库根目录执行以下命令。服务端使用 Python 3.10，示例适用于 Linux。

```bash
cd yaj-workbench
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python app.py
```

打开 [本地工作台](http://127.0.0.1:7799/)。可用环境变量 `WB_PORT` 更改端口。首次启动时应用会在当前项目的 `data/` 下初始化数据库。

需要执行设计任务时，另开终端进入 `yaj-workbench/`，启动一个后台进程。

```bash
.venv/bin/python design_worker.py
```

服务器的 WSGI 入口为 `wsgi:app`。使用 Gunicorn 时需另行安装 `gunicorn`，并在反向代理层配置登录验证。启动前请为图像处理准备中文字体。链接采集需要 Chrome 或 Playwright 的 Chromium 浏览器。

## 本地配置与数据

| 路径 | 用途 |
| --- | --- |
| `data/workbench.db` | 商品、供应商、设计任务及模型设置。模型密钥通过工作台设置页填写。 |
| `data/word_rules.json` | 自定义词和停用的内置规则。新环境默认使用内置规则，可在 [违禁词管理](http://127.0.0.1:7799/#rules) 中维护。 |
| `data/uploads/`、`data/out/` | 上传素材及生成结果。 |
| `templates/` | Linux 默认商品资料模板目录。导出时使用 `宜爱家-批量新增商品资料-*.xls`，可用 `WB_TEMPLATE_DIR` 指定其他目录。 |

这些文件由各部署环境单独保管。更新代码时保留已有的 `data/` 和 `templates/`。迁移自定义词表时，先备份目标环境的词表，再单独迁移 `data/word_rules.json`。
