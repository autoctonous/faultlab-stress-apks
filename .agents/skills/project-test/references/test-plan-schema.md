# 测试计划结构 v2

仓库根目录中的 `test-plan.yaml` 负责项目专属的测试路由。skill 执行器只进行确定性处理，不负责自行编写产品代码或测试代码。

根节点必须包含 `schema_version: 2`、`project.id`、`project.repo_root`、`case_library.path`、`execution.mandatory_static_target`、非空的 `test_assets.protected_paths`、`maintenance.editable_paths`、`suites` 和 `features`。

## 测试套件与证据

叶子套件的 `kind` 必须是 `static` 或 `dynamic`，并包含 argv 命令。禁止使用 shell 字符串。每条命令必须声明一项或多项证据检查：

```yaml
suites:
  unit:
    kind: static
    commands:
      - cwd: component/scripts
        argv: ["{python}", -m, pytest, -q]
        timeout_seconds: 300
        fail_on_skip: true
        evidence:
          - type: log
            regex: ['[1-9][0-9]* passed in']
```

组合套件只能包含 `includes`。每次功能测试或动态测试都会先自动展开 `execution.mandatory_static_target`，然后再执行动态用例。

证据类型：

- `log`：保存合并后的标准输出和标准错误日志；支持 `contains`、`regex` 和 `min_bytes`。
- `file`：必需文件；支持 `contains` 和 `min_bytes`。
- `glob`：必需文件匹配模式；支持 `min_count` 和 `min_bytes`。
- `json`：解析 JSON，并使用包含 `path` 以及 `equals`、`in`、`min_items` 或 `min_value` 的 `assertions` 进行检查。
- `json_schema`：执行 JSON 检查，并使用 `schema` 进行结构校验。
- `junit`：解析 XML，检查 `min_tests`、零失败/错误以及 `allow_skips`。

所有匹配的证据文件都必须记录文件大小和 SHA-256。

本仓库的 Ruff 门禁检查语法、无效代码类别和新增的未定义名称。计划中只对 `sat/reporter/result.py` 里既有的 `Tuple` 注解问题做了精确放行；不得扩大该例外范围。完整的主机端 pytest 和隔离 wheel 构建仍然是强制项。

## 运行依赖

依赖定义支持 `binary`、`environment`、`variable`、`path_variable` 和 `path`。选中的叶子套件或用例可以在 `requires`/`requirements` 中引用这些依赖。缺少依赖时，必须在执行命令前判定失败。

运行时占位符包括 `{python}`、`{repo_root}`、`{plan_dir}`、`{plan_path}`、`{artifact_dir}`、`{command_index}`、用例库中的 `{case_id}`/`{selector}`、计划变量以及 `--var key=value`。相对形式的 `path_variable` 值从仓库根目录解析。

## 覆盖范围与功能

`coverage.subject_paths` 限定需要功能覆盖的文件；`coverage.ignore_paths` 排除生成文件。每个功能都需要声明路径匹配模式和动态用例 ID：

```yaml
features:
  reporting:
    paths: [component/reporter/**, component/tests/test_report*.py]
    dynamic_cases: [REPORT-DEMO-001, REPORT-DEVICE-001]
```

每项范围内的变更都必须映射到某个功能。功能到用例、用例到功能的映射必须双向一致。只有确实无法从动态场景中获益的行为才可以设置 `dynamic_required: false`，同时仍需保留完整静态覆盖。

## 测试清单

清单命令支持 `pytest_collect` 和 `nonempty_lines`。`expected_count` 用于发现测试收集数量漂移。设置 `catalog_executor` 后，`inventory --check` 会要求收集到的 pytest 节点 ID 与用例库选择器严格一一对应，并拒绝未登记、未知或重复的用例。
