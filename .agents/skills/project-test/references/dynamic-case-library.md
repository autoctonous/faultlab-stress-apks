# 动态用例库

`test_cases/dynamic-cases.yaml` 是持续维护和扩充的业务场景目录。用例描述应便于阅读，但每个用例还必须绑定确定性执行器和选择器。

## 用例库结构

```yaml
schema_version: 1
executors:
  device-pytest:
    requires: [adb, device, fault_apk]
    command:
      cwd: path/to/scripts
      argv: ["{python}", -m, pytest, -q, "{selector}", --junitxml, "{artifact_dir}/{case_id}.xml"]
      timeout_seconds: 1200
      fail_on_skip: true
      evidence:
        - type: junit
          path: "{artifact_dir}/{case_id}.xml"
          min_tests: 1
          allow_skips: false
cases:
  - id: stable-business-id
    title: 便于理解的用例标题
    description: 使用自然语言描述需要证明的行为和风险。
    features: [feature-id]
    executor: device-pytest
    selector: tests/device/test_example.py::test_behavior
    timeout_seconds: 1200
    requirements: [adb, device, fault_apk]
    arrange: 确定性的初始状态和测试夹具。
    act: 用户或设备操作，或者注入的事件。
    observe: 需要收集的外部信号和输出物。
    assert: 输出物中必须成立的语义事实。
    cleanup: 可重复执行的恢复操作及其验证方式。
    expected_outputs:
      - JUnit 包含一个通过的测试，且没有跳过、失败或错误。
      - report.json 满足结构定义和业务行为专属断言。
```

## 编写规则

- 自然语言需求只有在用例库条目和确定性实现同时存在后才可执行。不得假装任意自然语言描述都能直接执行。
- 使用可观察的业务结果。本仓库以 `report.json` 为权威输出；HTML、CSV、事件文件、logcat 片段、墓碑文件、跟踪文件、JUnit 和清理状态属于辅助输出物。
- 前置准备和操作数据必须确定且有边界。声明所有设备、模拟器、APK、SDK、二进制程序、文件和能力依赖。
- 根据场景需要覆盖正向、反向、边界、失败、并发/多进程、恢复、隐私和清理场景。
- 设备故障用例必须使用共享的 `test_apps/fault_lab` APK 及其重置协议。破坏性操作或重启场景必须被明确选中，并先进行试运行。
- 一个选择器必须只收集预期的测试。`inventory --check` 用于发现未知、重复和未登记的设备选择器。
- 不得因为用例当前失败就删除它。只有当预期契约仍然正确时才修复实现；否则需要记录合理的契约变更。
