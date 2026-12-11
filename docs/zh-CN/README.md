<!-- Generated from the root README.md. Edit that file instead. -->

<div align="center">

# LunarKernel

### 插件

**今夜月色真美，风也温柔**

![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-7aa2f7?style=flat-square&labelColor=2b2d42)
![Status: in development](https://img.shields.io/badge/status-in%20development-e0af68?style=flat-square&labelColor=2b2d42)
![lunar: plugin vendor](https://img.shields.io/badge/lunar-plugin%20vendor-9ece6a?style=flat-square&labelColor=2b2d42)

[Bilingual · 双语](../../README.md) | [English](../en/README.md) | [简体中文](README.md)

</div>

## 简介

LunarKernel 构建工具 lunar 的官方插件。

本仓是一个无特性 vendor：根 `vendor.toml` 不写 `namespace`，lunar 只读这个文件和它列出的插件目录，不扫描特性或模块组。

## 使用

在项目 `lunar.toml` 的 `vendor` 列表里写上本仓，不写 `ref`（lunar 锁本地克隆 `main` 的一个提交）：

```toml
vendor = [
  # After the entry of the lunar vendor:
  {
    id = "lunar-plugins",
    local = "../lunarkernel_plugins_oss",
    url = "https://github.com/Lunation-Studio/lunarkernel_plugins_oss",
  },
]
```

再信任它跑 host 插件，锁定后运行插件：

```sh
lunar trust add github.com/Lunation-Studio/lunarkernel_plugins_oss --plugins host
lunar vendor lock     # locks the main commit of each vendor and its plugins in lunar.lock
lunar plugin run device-bench <BUILD> -- ingest --raw <raw run directory>
```

有特性的 vendor 要让这些插件作用到自己，就在它的 `vendor.toml` 的 `requires` 里写 `{ id = "lunar-plugins", features = false }`。无特性 vendor、插件协议和权限见构建仓的 `docs/zh-CN/reference/plugins.md`。

## 布局

- `vendor.toml` 给出 vendor 名（`id = "lunar-plugins"`，不写 `namespace`），在 `plugins` 里列插件目录。
- 每个插件一个目录，目录里有它的 `plugin.toml`。

## device-bench

`device-bench` 是真机测量的电脑端：Python 插件，权限 `host`。`exec` 入口是 `bin/device-bench`，解释器取 `DEVICE_BENCH_PYTHON`（缺省 `python3`），依赖见它的 `requirements.txt`。

```sh
lunar plugin run device-bench <BUILD> -- ingest --raw <raw run directory> \
  [--compare <other run directory>] [--aa <A/A comparison run directory>]
```

- **输入**：已经从手机采回的数据（Perfetto trace、节点采样、`iterations.json`），入库为 `data.sqlite`。插件自己不操作手机。
- **指标**：按场景算帧率、掉帧、帧时间分位、功耗、能耗/帧、温升、限频、启动耗时、后台留存等，写进 `metrics.json`。`result.json` 的 `metrics` 取自这个文件，名字形如 `S4.jank_pct`。
- **对照**：给了对照运行时，用自助法算差值的置信区间，再参考 A/A 噪声判定每个指标变好还是变差。报告写在 `report/report.md`，另有图。
- **检查**：`raw.valid`、`iterations.ok_ratio`（不低于 80%）和 `stability`（ANR、崩溃、内核告警都为 0）。原始目录不合契约时插件退出码为 4。

原始运行目录、库表和指标的定义见 [device-bench/README.md](../../device-bench/README.md)。

## 测试

```sh
python3 -m pytest device-bench/tests
```

## 许可证

Apache-2.0 ([LICENSE](../../LICENSE)).
