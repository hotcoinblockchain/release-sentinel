# 发布到 PyPI

发行名为 `release-sentinel`，版本来源是 `pyproject.toml` 中的 `[project].version`。发布使用 Python 3.12 和现有 setuptools 后端。workflow 校验 wheel 的 `METADATA` 和 sdist 的 `PKG-INFO`，并将同一次构建的两个文件交给发布 job。

发布后可通过 `python -m pip install release-sentinel` 安装发行版，并在运行目录用 `release-sentinel` 命令启动后台和 Worker。 [安装和启动说明](../README.md#从-pypi-安装)

## 一次性设置

先用本地 `git remote -v` 和项目的 GitHub 页面核对正式仓库的 owner 和名称。在该仓库的 **Settings → Secrets and variables → Actions → Variables** 新建仓库变量 `PYPI_PUBLISH_REPOSITORY`，值设为正式仓库的 `OWNER/REPOSITORY`。发布 job 要求仓库身份与该变量匹配，且当前仓库为源仓库。 [GitHub 仓库变量](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables#creating-configuration-variables-for-a-repository)

| PyPI Trusted Publisher 字段 | 值 |
| --- | --- |
| PyPI project name | `release-sentinel` |
| GitHub owner | `OWNER`，正式仓库的账号或组织名 |
| Repository name | `REPOSITORY`，正式仓库名 |
| Workflow filename | `publish-pypi.yml` |
| Environment name | `pypi` |

已有项目可在 PyPI 项目设置的 Publishing 页面添加 GitHub Trusted Publisher。首次发布可在 PyPI 账户的 Publishing 页面添加 Pending Publisher，首次成功上传时创建项目。包名可用性和账户权限以 PyPI 页面实际结果为准。 [已有项目配置](https://docs.pypi.org/trusted-publishers/adding-a-publisher/) · [Pending Publisher](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/)

在 GitHub 仓库的 **Settings → Environments** 创建 `pypi`。如设置发布分支和标签规则，允许版本标签及准备通过手动运行发布的分支或标签。设置仓库变量后，合法标签会自动进入发布 job。若该 Environment 已有审批规则，发布 job 会按现有规则等待审批。发布 job 通过 OIDC 获取临时凭据。 [GitHub Environment](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments) · [PyPI Trusted Publishing](https://docs.pypi.org/trusted-publishers/using-a-publisher/)

## 自动发布

先在 `pyproject.toml` 更新版本并提交，再从该提交创建并推送对应标签。下面的 `1.2.3` 代表已提交的包版本，`origin` 代表已核实的项目远端。

```bash
git tag v1.2.3
git push origin refs/tags/v1.2.3
```

本地创建标签后，需要推送该标签才会触发远程 Actions。自动发布要求标签形如 `v1.2.3`，每段为零或无前导零的整数。workflow 的标签过滤负责匹配触发事件，构建校验会再次检查完整标签，并要求两个发行物元数据中的版本均为 `1.2.3`。

## 手动发布

先让 workflow 文件进入默认分支，再打开 **Actions → Publish to PyPI → Run workflow**，选择分支或标签。运行会按事件记录的提交 SHA 构建、验证并上传，包版本来自所选提交。手动发布还允许有效的公开 PEP 440 预发布版本，如 `1.2.3rc1`。若所选标签符合 `vX.Y.Z` 格式，发行物版本也必须与标签一致。 [手动运行 workflow](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)

## 查看结果和处理失败

在 Actions 的对应运行中查看 `build` 和 `publish` 日志。运行摘要的 **Artifacts** 提供 `pypi-distributions-<run_id>-<run_attempt>`，其中包含校验过的 wheel 和 sdist。发布 job 按 build 输出的 artifact ID 下载该份发行物。

遇到重复文件或部分上传时，先对照发布日志和 PyPI 该版本的文件列表，确认各文件的实际状态，并留存该次构建产物。重复文件会报错。需要发布修正内容时，更新包版本后创建新的发行版本。

## 本地验证

使用 Python 3.12，在仓库根目录执行以下命令。安装验证会创建独立临时虚拟环境和 SQLite 数据库，从仓库外执行 wheel 安装的 `release-sentinel` 命令，并核对项目模块、模板和静态资源。

```bash
python -m pip install build twine packaging
dist_dir=$(mktemp -d)
python -m build --outdir "$dist_dir"
python -m twine check --strict "$dist_dir"/*
python scripts/check_dist.py --dist-dir "$dist_dir" \
  --event workflow_dispatch --ref-type branch --ref-name local
python scripts/check_wheel.py --dist-dir "$dist_dir"
```
