<!-- Generated from the root README.md. Edit that file instead. -->

<div align="center">

# LunarKernel

### Plugins

**The moon is lovely tonight, and the wind is gentle.**

![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-7aa2f7?style=flat-square&labelColor=2b2d42)
![Status: in development](https://img.shields.io/badge/status-in%20development-e0af68?style=flat-square&labelColor=2b2d42)
![lunar: plugin vendor](https://img.shields.io/badge/lunar-plugin%20vendor-9ece6a?style=flat-square&labelColor=2b2d42)

[Bilingual · 双语](../../README.md) | [English](README.md) | [简体中文](../zh-CN/README.md)

</div>

## About

The official plugins of lunar, the LunarKernel build tool.

This repository is a vendor without features: its root `vendor.toml` has no `namespace`, so lunar reads only that file and the plugin directories it lists, never features or module groups.

## Use

List this repository in the `vendor` list of the project's `lunar.toml`, without `ref` (lunar locks one commit of the local clone's `main`):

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

Then trust it for host plugins, lock it and run a plugin:

```sh
lunar trust add github.com/Lunation-Studio/lunarkernel_plugins_oss --plugins host
lunar vendor lock     # locks the main commit of each vendor and its plugins in lunar.lock
lunar plugin run device-bench <BUILD> -- ingest --raw <raw run directory>
```

A vendor with features that wants these plugins to act on it lists `{ id = "lunar-plugins", features = false }` in the `requires` of its `vendor.toml`. `docs/en/reference/plugins.md` in the build repository describes vendors without features, the plugin protocol and the permissions.

## Layout

- `vendor.toml` names the vendor (`id = "lunar-plugins"`, no `namespace`) and lists the plugin directories in `plugins`.
- Each plugin lives in its own directory, next to its `plugin.toml`.

## device-bench

`device-bench` is the host side of the real-device measurements: a Python plugin with the `host` permission. Its `exec` entry point is `bin/device-bench`. The interpreter comes from `DEVICE_BENCH_PYTHON` (default `python3`), and the dependencies are in its `requirements.txt`.

```sh
lunar plugin run device-bench <BUILD> -- ingest --raw <raw run directory> \
  [--compare <other run directory>] [--aa <A/A comparison run directory>]
```

- **Input**: data already collected on the phone (Perfetto traces, node samples, `iterations.json`), imported into `data.sqlite`. The plugin does not drive the phone itself.
- **Metrics**: per scenario, such as frame rate, dropped frames, frame time quantiles, power, energy per frame, temperature rise, frequency throttling, launch time and background retention, in `metrics.json`. The `metrics` of `result.json` come from this file, with names such as `S4.jank_pct`.
- **Comparison**: given a comparison run, bootstrap confidence intervals for the differences, judged against the A/A noise to decide whether each metric improved or regressed. The report is `report/report.md`, with plots.
- **Checks**: `raw.valid`, `iterations.ok_ratio` (at least 80%) and `stability` (no ANRs, crashes or kernel warnings). A raw directory that does not meet the contract makes the plugin exit with code 4.

[device-bench/README.md](../../device-bench/README.md) describes the raw run directory, the database tables and the metrics.

## Tests

```sh
python3 -m pytest device-bench/tests
```

## License

Apache-2.0 ([LICENSE](../../LICENSE)).
