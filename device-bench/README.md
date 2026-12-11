# device-bench (host) · device-bench（电脑端）

Convert raw run directories collected from real Android devices into SQLite databases, scenario metrics, and static reports. The plugin supports A/B bootstrap confidence intervals and A/A noise calibration. It analyzes existing data only on the host and does not connect to the phone.<br>
<sub>把采集端产出的 Android 真机原始运行目录转换成 SQLite、场景指标与静态报告；支持 A/B 自助法置信区间和 A/A 噪声标定。本插件只在宿主机分析已有数据，不连接手机。</sub>

The authoritative definition is [CONTRACT.md](CONTRACT.md) in the same directory. The contract defines metrics, units, table schemas, and decision rules. For the Lunar interface, see `docs/en/reference/plugins.md` and `crates/plugin-api/src/lib.rs` in the build repository.<br>
<sub>指标、单位、表结构和判定规则见同目录的[契约](CONTRACT.zh-CN.md)。Lunar 接口见构建仓的 `docs/zh-CN/reference/plugins.md` 和 `crates/plugin-api/src/lib.rs`。</sub>

Lunar reads the plugin definition from `plugin.toml`, where `schema = 1` specifies the configuration version and `description` provides the plugin description.<br>
<sub>Lunar 从 `plugin.toml` 读取插件定义，其中 `schema = 1` 指定配置版本，`description` 提供插件说明。</sub>

## Installation · 安装

The source uses Python 3.10+ syntax. `requirements.txt` pins perfetto 0.59.1, matplotlib 3.11.2, and zstandard 0.25.0. **The pinned matplotlib requires Python ≥3.11.** For Python 3.10, choose and verify a compatible matplotlib 3.10.x version.<br>
<sub>源码使用 Python 3.10+ 语法。`requirements.txt` 固定了 perfetto 0.59.1、matplotlib 3.11.2、zstandard 0.25.0。**固定版本的 matplotlib 要求 Python ≥3.11。** 用 Python 3.10 时，请另选支持它的 matplotlib 3.10.x 并验证。</sub>

Run the following from the root of this repository.<br>
<sub>在本仓根目录执行：</sub>

```sh
python3 -m venv .venv-device-bench
. .venv-device-bench/bin/activate
python -m pip install -r device-bench/requirements.txt
chmod +x device-bench/bin/device-bench
export PYTHONPATH="$PWD/device-bench${PYTHONPATH:+:$PYTHONPATH}"
export DEVICE_BENCH_PYTHON="$PWD/.venv-device-bench/bin/python"
```

The only direct dependencies outside the standard library are perfetto, matplotlib, and zstandard. zstandard is needed only when reading or generating compressed data. matplotlib uses the Agg backend. pip installs the transitive dependencies from requirements. On first use, perfetto may download its pinned version of trace_processor_shell. For offline use, cache it in advance or specify it explicitly.<br>
<sub>除标准库外，只直接使用 perfetto、matplotlib、zstandard；zstandard 仅在读取或生成压缩数据时需要，matplotlib 用 Agg 后端。requirements 的间接依赖由 pip 安装。首次使用 perfetto 时可能下载其固定版本的 trace_processor_shell；离线环境应预先缓存或显式指定：</sub>

```sh
export DEVICE_BENCH_TP_SHELL=/absolute/path/to/trace_processor_shell
```

`ingest --tp-shell PATH` takes precedence over this environment variable. The wrapper script uses `${DEVICE_BENCH_PYTHON:-python3}` and automatically sets PYTHONPATH for the plugin directory. When Lunar starts the plugin from the run directory, there is no need to change the working directory by hand.<br>
<sub>`ingest --tp-shell PATH` 优先于该环境变量。包装脚本使用 `${DEVICE_BENCH_PYTHON:-python3}` 并自动设置插件目录的 PYTHONPATH；Lunar 从运行目录启动插件时无需手工切换工作目录。</sub>

## Raw run directory summary · 原始运行目录摘要

```text
raw-run/
  meta.json
  iterations.json
  raw/S0-1.perfetto-trace[.zst]
  raw/S0-1.samples.csv[.zst]
  ...
```

- All timestamps use the phone's CLOCK_BOOTTIME clock and are in nanoseconds.<br>
  <sub>所有时间戳为手机 CLOCK_BOOTTIME 纳秒。</sub>
- meta has `schema_version=1` and `kind=device-bench-raw`. Other fields may be omitted and default to null. It records the device, kernel, refresh rate, current and voltage units and signs, clusters, thermal zones, and other details. After multiplying the current by current_sign, positive values indicate discharge.<br>
  <sub>meta 的 `schema_version=1`、`kind=device-bench-raw`；其余字段可缺省为 null。记录设备、内核、刷新率、电流/电压单位及符号、簇和温区等。电流乘 current_sign 后正值表示放电。</sub>
- iterations is an array with scenario, kind, rep, start_ns, end_ns, and status. status is ok / failed / void. Optional fields are trace, samples, marks, wakeup_sources, package, launches, retention, and stability. See the contract for field details. Light-load repetitions (idle, standby) also get frequency overshoot and wakeup source tables (contract section 3.2). Every repetition with scheduler data and at least two clusters gets cluster placement metrics (section 3.3); repetitions with a package or trace startups get futex wakeup metrics when the trace has `sys_futex` events (section 3.4).<br>
  <sub>iterations 为数组，包含 scenario、kind、rep、start_ns、end_ns、status；status 为 ok / failed / void。可选 trace、samples、marks、wakeup_sources、package、launches、retention、stability，字段细节见契约。轻载重复（idle、standby）另有调频超出量和唤醒源表（契约 3.2 节）。有调度数据且至少两个簇的重复都有簇分布指标（3.3 节）；有 package 或 trace 启动、trace 里又有 `sys_futex` 事件的重复另有 futex 唤醒指标（3.4 节）。</sub>
- Raw file references must be relative paths within the run directory. Absolute paths, `..`, and symlinks that resolve outside the directory are prohibited. The output directory must be outside the raw directory.<br>
  <sub>原始文件引用必须是运行目录内的相对路径；禁止绝对路径、`..` 和解析后越界的符号链接。输出目录必须位于原始目录之外。</sub>
- samples is a long-format CSV with the header `ts_ns,signal,value`. Ingestion preserves the original current and voltage values and derives power as power_mw. It converts temperatures from millidegrees Celsius to `temp_<name>_c`.<br>
  <sub>samples 为长表 CSV，表头 `ts_ns,signal,value`。入库保留原始电流/电压，派生功率 power_mw；温度从毫摄氏度转为 temp_<名>_c。</sub>
- Ingestion includes failed / void repetitions, and the report lists them. Metric statistics use only ok repetitions. If an optional trace module or table is missing, ingestion records it in notes and continues.<br>
  <sub>failed / void 仍入库并在报告列出，指标统计只使用 ok 重复。可选 trace 模块或表缺失记入 notes，继续入库。</sub>

## Standalone commands · 独立命令

The following paths are examples. raw and out are separate directories.<br>
<sub>以下路径仅为示例；raw、out 分别是不同目录：</sub>

```sh
python -m device_bench synth /tmp/bench-raw-A --label A --seed 0
python -m device_bench synth /tmp/bench-raw-AA --label AA --seed 1
python -m device_bench synth /tmp/bench-raw-B --label B --seed 2 \
  --jank-scale 1.3 --power-scale 1.1 --launch-scale 1.2 --kill-shift 1
python -m device_bench ingest /tmp/bench-raw-A /tmp/bench-out-A
python -m device_bench ingest /tmp/bench-raw-AA /tmp/bench-out-AA
python -m device_bench ingest /tmp/bench-raw-B /tmp/bench-out-B --tp-shell "$DEVICE_BENCH_TP_SHELL"
python -m device_bench report /tmp/bench-out-B --compare /tmp/bench-out-A --aa /tmp/bench-out-AA
```

To view a single run, use `python -m device_bench report /tmp/bench-out-B`. Pass `--aa` together with `--compare` and point it to the second measurement of the same A kernel.<br>
<sub>仅看单次运行时用 `python -m device_bench report /tmp/bench-out-B`。`--aa` 必须和 `--compare` 一起给出，指向同一 A 内核的第二遍测量。</sub>

## Lunar plugin · Lunar 插件

```sh
lunar plugin run device-bench BUILD -- ingest --raw /absolute/raw-B \
  --compare /absolute/out-A --aa /absolute/out-AA
```

compare / aa can point to an existing plugin run directory or to the out directory of a standalone command. Either type of directory should contain data.sqlite directly. Lunar puts user arguments in both argv and context.run.args. The entry point also supports getting context from stdin alone or reading the same context.json from LUNAR_PLUGIN_CONTEXT. It ignores unknown context fields.<br>
<sub>compare / aa 可以是已有插件运行目录或独立命令的 out 目录，两者都应直接包含 data.sqlite。用户参数由 Lunar 同时放在 argv 与 context.run.args；入口也支持只从 stdin 获取 context，或从 LUNAR_PLUGIN_CONTEXT 读取同一 context.json。忽略未知上下文字段。</sub>

The plugin writes its output to context.run.dir (LUNAR_PLUGIN_OUT) and generates a result.json that conforms to lunar-plugin-api v1. If meta.kernel.build_id differs from the context or is missing, the plugin only records a note. The plugin runs the following checks.<br>
<sub>插件输出位于 context.run.dir（LUNAR_PLUGIN_OUT），生成符合 lunar-plugin-api v1 的 result.json。meta.kernel.build_id 与上下文不同（包括缺失）只记 note。检查项：</sub>

- raw.valid passes if the raw directory meets the contract.<br>
  <sub>raw.valid：原始目录通过契约校验。</sub>
- iterations.ok_ratio passes if ok / total ≥80%. It fails if there are no repetitions.<br>
  <sub>iterations.ok_ratio：ok / total ≥80%；没有重复时不通过。</sub>
- stability passes if ingestion returns a total of 0 stability events.<br>
  <sub>stability：入库返回的稳定性事件总数为 0。</sub>

An A/B performance regression alone does not change whether the plugin passes. Only these checks determine the pass status.<br>
<sub>A/B 性能变差本身不改变插件通过状态；通过状态只由上述检查决定。</sub>

## Output and statistics · 输出与统计

- `data.sqlite` contains raw series, events, per-repetition metrics, and notes as defined by contract v1.<br>
  <sub>`data.sqlite`：契约 v1 的原始序列、事件、每次重复指标和 notes。</sub>
- `metrics.json` is an array. Each item has exactly name, value, unit, and better. name is "scenario.metric". value is the scenario median, and the plugin takes its metrics from this file.<br>
  <sub>`metrics.json`：数组，每项恰为 name、value、unit、better；name 是“场景.指标”，value 为场景中位数，也是插件 metrics 的来源。</sub>
- `report/report.md` contains the summary table, failed and void repetitions, and notes.<br>
  <sub>`report/report.md` 列出汇总表、失败和作废的重复，以及 notes。</sub>
- The PNGs overlay power, phone body temperature, and cluster frequency caps. They also show a frame time CDF with markers at one and two vsync periods, launch time box plots, retention curves, stacked bars of CPU frequency residency, and a scatter plot of energy per frame versus P95 frame time. Plots without data show `No data`.<br>
  <sub>PNG 包括功率、机身温度和簇频率上限的叠图。另有帧时间 CDF（标出 1 和 2 个 vsync 周期）、启动耗时箱线图、留存曲线、CPU 频率驻留堆叠条、每帧能耗与 P95 帧时间的散点图。无数据图显示 `No data`。</sub>
- Only the plugin entry point writes `result.json`. It contains checks, metrics, artifacts with relative paths, and notes. Lunar maintains context.json, run.log, and run.json.<br>
  <sub>`result.json`：仅插件入口写入，包含 checks、metrics、相对路径 artifacts 与 notes；Lunar 自己维护 context.json、run.log、run.json。</sub>

out is always B, and compare is always A. The difference is median(B)−median(A). The calculation resamples each side with replacement 10,000 times with a fixed seed of 0 and uses a 95% percentile interval with linear interpolation. The relative difference divides the difference by |median(A)|. If the A median is 0, it displays n/a.<br>
<sub>out 总是 B，compare 总是 A；差值为 median(B)−median(A)。分别有放回重采样 10,000 次，固定种子 0，使用线性插值的 95% 百分位区间。相对差除以 |median(A)|；A 中位数为 0 时显示 n/a。</sub>

If the CI strictly excludes 0 and the absolute difference strictly exceeds the A/A noise, higher / lower determines whether the result is better or worse. Otherwise, the result is same. A/A noise is "the larger of the distances from its difference point estimate to the two CI endpoints". It is 0 if no A/A data is supplied. The result is n/a if either side has n<3, the metric is missing, better=null, or the supplied A/A data is insufficient. The report still shows any values it can calculate. Each database supports only one run and does not merge metrics that have the same name but different units or directions.<br>
<sub>CI 严格不含 0 且 |差值| 严格大于 A/A 噪声时，按 higher / lower 判 better 或 worse，否则为 same。A/A 噪声取“其差值点估计到 CI 两个端点距离的较大值”；未提供 A/A 时为 0。任一侧 n<3、缺少指标、better=null，或给定的 A/A 数据不足时为 n/a，仍展示能计算的数值。每个数据库仅支持一次运行，不合并不同单位或方向的同名指标。</sub>

Plot timelines are aligned to the start of each repetition. For each scenario, the plots use the ok repetition with the lowest rep. The frame CDF pools frames from the target process across ok repetitions. Retention uses the median across repetitions at each step. Residency aggregates CPU residency time by scenario and cluster. The legend always uses gray-blue for A and orange for B. Plot titles and axes are in English to avoid a dependency on Chinese fonts.<br>
<sub>曲线时间轴以各自重复起点对齐，每个场景取 rep 最小的 ok 重复。帧 CDF 汇集 ok 重复的目标进程帧；留存按 step 取重复中位数；驻留按场景/簇汇集 CPU 驻留时间。图例固定 A 灰蓝、B 橙，图内标题与坐标轴用英文，避免中文字体依赖。</sub>

## Exit codes · 退出码

The plugin entry point returns 0 on success, 3 on check failure, 4 if the arguments, context, or raw directory violate the contract, and 1 on internal error. It writes a complete result.json for both 0 and 3. The Lunar protocol allows it to omit the file for 4, and the plugin reports the error reason to stderr. The cli module handles argument parsing and exit behavior for the standalone CLI.<br>
<sub>插件入口：0 通过；3 检查失败；4 参数、上下文或原始目录不合契约；1 内部错误。0/3 均写完整 result.json，4 按 Lunar 协议允许不写，错误原因输出到 stderr。独立 CLI 的参数解析和退出行为由 cli 模块提供。</sub>

## Tests and interface conventions · 测试和接口约定

```sh
PYTHONPATH=device-bench python -m unittest discover -s device-bench/tests
```

stats tests need only the standard library. report tests construct a contract-compliant database by hand. plugin tests use synth to generate a real trace and run the entry point in a subprocess. Affected tests are skipped if matplotlib / perfetto or synth is unavailable. Actual logic failures are not converted to skip.<br>
<sub>stats 测试只需标准库；report 测试手工构造契约数据库；plugin 测试用 synth 生成真实 trace 并从子进程运行入口。matplotlib / perfetto 或 synth 不可用的相关测试会跳过；实际逻辑失败不会被转换成 skip。</sub>

When making changes, preserve public function signatures and the contract DDL. Bind all data values as SQL parameters. Do not concatenate scenario names, package names, or strings from traces into SQL. report reads only the structured database. plugin calls only the public interfaces of rawdir, ingest, schema, and report. The raw directory is always read-only. Do not write reports back to raw. PNG file names are generated from fixed numbers.<br>
<sub>修改时保持公开函数签名及契约 DDL，所有数据值用 SQL 参数绑定，不把场景、包名或 trace 内字符串拼进 SQL。report 仅消费结构化库，plugin 仅调用 rawdir、ingest、schema、report 的公开接口。原始目录始终只读；不要把报告写回 raw。PNG 文件名由固定编号产生。</sub>
