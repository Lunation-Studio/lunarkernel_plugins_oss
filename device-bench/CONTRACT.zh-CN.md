# device-bench 电脑端契约 v1

英文原文：[CONTRACT.md](CONTRACT.md)，两者不一致时以英文版为准。

`device-bench` 在电脑端运行，把手机采回的数据入库，算指标、做统计、出报告。采集器须按第 1 节的格式提供原始运行目录。

## 1. 原始运行目录（采集端产出，电脑端只读）

```
<raw>/
  meta.json
  iterations.json
  raw/<scenario>-<rep>.perfetto-trace[.zst]
  raw/<scenario>-<rep>.samples.csv[.zst]
  raw/logcat.txt[.zst]、raw/dmesg.txt[.zst]（可选）
```

所有时间戳都是手机 `CLOCK_BOOTTIME` 纳秒（和 Perfetto trace 默认时钟一致）。

### meta.json

```json
{
  "schema_version": 1,
  "kind": "device-bench-raw",
  "created_utc": "2026-11-20T03:00:00Z",
  "device": {"model": "popsicle", "serial_hash": "sha256 前 12 位", "fingerprint": "...", "soc": "sm8850"},
  "kernel": {"label": "lunar-6.12-sched1", "uname": "...", "build_id": "lunar 构建 id 或 null", "stock": false, "boot_sha256": "..."},
  "display": {"refresh_hz": 120, "brightness": 128, "auto_brightness": false},
  "battery": {"current_unit": "uA", "current_sign": 1, "voltage_unit": "uV", "level_start": 72, "temp_start_c": 30.5, "charging": false},
  "clusters": [{"id": 0, "cpus": [0,1,2,3,4,5], "freqs_khz": [384000, "..."]}],
  "sched": {"window_ns": 16000000},
  "thermal_zones": {"skin": "thermal_zone63", "battery": "thermal_zone80"},
  "apps": {"com.android.settings": "versionCode"},
  "plan": {"name": "default", "sha256": "..."},
  "collector": {"name": "device-bench", "version": "1"}
}
```

`current_sign`：乘上它之后正数表示放电。缺的字段按 null 处理，不报错。`sched.window_ns` 是调频超出量（3.2 节）用的调度负载窗口，没有时用 16 ms（WALT 默认）。

### iterations.json

数组，每个元素是一次重复：

```json
{
  "scenario": "S4",
  "kind": "scroll",
  "rep": 1,
  "start_ns": 123, "end_ns": 456,
  "status": "ok",
  "reason": null,
  "trace": "raw/S4-1.perfetto-trace.zst",
  "samples": "raw/S4-1.samples.csv.zst",
  "package": "com.android.settings",
  "launches": [{"package": "...", "type": "cold", "total_ms": 512.0, "source": "am_start"}],
  "retention": [{"step": 1, "package": "...", "alive": ["...", "..."]}],
  "stability": {"anr": 0, "crash": 0, "kernel_warn": 0}
}
```

- `kind` 取 `idle`（S0）、`launch_cold`（S1）、`launch_warm`（S2）、`retention`（S3）、`scroll`（S4）、`video`（S5）、`game`（S6）、`stress`（S7）、`standby`（S8）、`launch_chain`（L3：脚本连续冷启动应用，每次用回桌面手势打断启动动画，见 3.1 节）、`chat`（C1：在 `package` 已打开的对话里打字并上下翻聊天记录，不发送）。
- `status` 取 `ok` / `failed` / `void`（作废，例如中途温度超限），`reason` 写原因。非 `ok` 的重复照样入库，但不进指标统计。
- `trace`、`samples`、`marks`、`wakeup_sources`、`package`、`launches`、`retention`、`stability` 都可省略。`wakeup_sources` 是内核 wakeup source 快照的相对路径（见下面 wakeup.csv 一节）。`marks` 是输入标记的 JSON Lines 文件的相对路径（见下面 marks.jsonl 一节）；`launch_chain` 重复要有它，`package` 写桌面应用。`launches` 是 `am start -W` 的结果，trace 里的启动数据优先，没有时才用它。

### marks.jsonl

每行一个 JSON 对象，由触摸回放工具在注入输入时写出。`type` 取 `tap`、`swipe`、`mark`；`label` 是字符串；`down_ns`（手指按下，或普通标记的时间）和可选的 `up_ns` 是 `CLOCK_BOOTTIME` 纳秒。其他字段（`x`、`y`、`x2`、`y2`）忽略。标签为 `tap:<包名>` 的点击表示启动该应用；`begin`、`end` 标记界定整轮。

```json
{"type":"tap","label":"tap:com.example.app","x":300,"y":2500,"down_ns":1183068461800,"up_ns":1183108453135}
```

### wakeup.csv

内核 wakeup source（`/sys/class/wakeup/wakeup*/`），在 `start_ns` 之前和 `end_ns` 之后各读一次。表头 `phase,name,active_count,event_count,wakeup_count,expire_count,total_time_ms,prevent_suspend_time_ms`；`phase` 取 `start` 或 `end`，其余列是同名 sysfs 文件。同名的 source 相加；开始时没有的名字从 0 算起，计数倒退的名字丢弃。

```text
phase,name,active_count,event_count,wakeup_count,expire_count,total_time_ms,prevent_suspend_time_ms
start,alarmtimer,12,12,3,0,451,0
end,alarmtimer,15,15,4,0,602,0
```

### samples.csv

长表，带表头 `ts_ns,signal,value`。信号名：

| signal | 单位 | 说明 |
|---|---|---|
| `bat_current` | meta 里的 `current_unit` | 原始值，入库时换算 |
| `bat_voltage` | meta 里的 `voltage_unit` | 同上 |
| `temp_<名>` | 毫摄氏度（sysfs 原值） | `<名>` 取 meta `thermal_zones` 的键，如 `temp_skin` |
| `cpu_maxfreq_c<id>` | kHz | 各簇 `scaling_max_freq`（判断温控压频） |
| `cooling_<名>` | 等级 | cooling device `cur_state` |
| `gpu_freq` | Hz | kgsl |
| `gpu_busy` | % | kgsl |
| `mem_available` | kB | `/proc/meminfo` |
| `psi_<cpu\|memory\|io>_some_avg10` | % | `/proc/pressure/*` |

不认识的信号原样入库。

## 2. data.sqlite（电脑端产出）

```sql
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);           -- schema_version、framework_version、raw meta.json 原文
CREATE TABLE runs (id INTEGER PRIMARY KEY, label TEXT NOT NULL, stock INTEGER NOT NULL, device TEXT, build_id TEXT, created_utc TEXT, raw_dir TEXT);
CREATE TABLE iterations (id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id), scenario TEXT NOT NULL, kind TEXT NOT NULL, rep INTEGER NOT NULL, start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, status TEXT NOT NULL, reason TEXT, package TEXT, UNIQUE(run_id, scenario, rep));
CREATE TABLE series (iteration_id INTEGER NOT NULL REFERENCES iterations(id), ts_ns INTEGER NOT NULL, signal TEXT NOT NULL, value REAL NOT NULL);
CREATE INDEX series_by_signal ON series(iteration_id, signal, ts_ns);
CREATE TABLE frames (iteration_id INTEGER NOT NULL, layer TEXT, process TEXT, expected_start_ns INTEGER, expected_dur_ns INTEGER, actual_start_ns INTEGER NOT NULL, actual_dur_ns INTEGER NOT NULL, jank_type TEXT, present_type TEXT);
CREATE TABLE launches (iteration_id INTEGER NOT NULL, package TEXT NOT NULL, type TEXT, total_ms REAL NOT NULL, source TEXT NOT NULL);   -- source: trace / am_start
CREATE TABLE kills (iteration_id INTEGER NOT NULL, ts_ns INTEGER NOT NULL, process TEXT, pid INTEGER, oom_adj INTEGER, source TEXT NOT NULL);
CREATE TABLE retention (iteration_id INTEGER NOT NULL, step INTEGER NOT NULL, package TEXT NOT NULL, alive_count INTEGER NOT NULL);
CREATE TABLE cpufreq_residency (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, freq_khz INTEGER NOT NULL, dur_ns INTEGER NOT NULL);
CREATE TABLE metrics (iteration_id INTEGER NOT NULL, name TEXT NOT NULL, value REAL NOT NULL, unit TEXT, better TEXT, PRIMARY KEY (iteration_id, name));
CREATE TABLE notes (iteration_id INTEGER, text TEXT NOT NULL);
CREATE TABLE marks (iteration_id INTEGER NOT NULL, ts_ns INTEGER NOT NULL, end_ns INTEGER, type TEXT NOT NULL, label TEXT NOT NULL);
CREATE TABLE startups (iteration_id INTEGER NOT NULL, package TEXT NOT NULL, type TEXT, ts_ns INTEGER NOT NULL, dur_ns INTEGER NOT NULL);
CREATE TABLE thread_states (iteration_id INTEGER NOT NULL, process TEXT NOT NULL, thread TEXT NOT NULL, state TEXT NOT NULL, cluster INTEGER, dur_ns INTEGER NOT NULL);
CREATE TABLE freq_demand (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, freq_khz INTEGER NOT NULL, needed_khz INTEGER NOT NULL, active_ns INTEGER NOT NULL);
CREATE TABLE wake_sources (iteration_id INTEGER NOT NULL, cluster INTEGER NOT NULL, cause TEXT NOT NULL, source TEXT NOT NULL, target TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE task_wakeups (iteration_id INTEGER NOT NULL, waker TEXT NOT NULL, wakee TEXT NOT NULL, count INTEGER NOT NULL);
CREATE TABLE kernel_wakeups (iteration_id INTEGER NOT NULL, name TEXT NOT NULL, active_count INTEGER NOT NULL, event_count INTEGER NOT NULL, wakeup_count INTEGER NOT NULL, expire_count INTEGER NOT NULL, total_time_ms INTEGER NOT NULL, prevent_suspend_time_ms INTEGER NOT NULL);
```

查询 v1 数据库的 `marks`、`startups`、`thread_states` 前，先检查这些表是否存在。`marks` 记每次重复的采集标记。`startups` 记 trace 内每次应用启动的开始时间。`thread_states` 只在 `launch_chain` 时填。它按进程、线程（主线程记 `main`）、状态组（`running`、`runnable`、`io`、`sleep`）和簇（只计 `running`）累计重复内的时间。它覆盖桌面应用、被点的应用、`surfaceflinger`、`system_server` 的主线程和 `RenderThread`、`RenderEngine`、`android.anim`、`android.display` 线程。

入库换算后的 `series` 信号：`power_mw`（电流×电压，正数=放电）、`temp_<名>_c`（摄氏度）、其余原样。原始 `bat_current`、`bat_voltage` 也保留。

只有 `idle`、`standby` 重复的 trace 里有调度或 cpuidle 数据时，才填 `freq_demand`、`wake_sources`、`task_wakeups`（见 3.2 节）。任何 kind 的重复只要提供 `wakeup_sources` 快照，`kernel_wakeups` 就按名字记差值。

meta 键 `iteration.<id>.placement`、`iteration.<id>.futex` 记 3.3、3.4 节的 JSON 结果。两者都有 `values`（指标）。placement 另有 `big_cluster`、`big_wake_classes`（`kthread`、`collector`、`proc_on_big`、`lone`、`proc_only_this_thread` 各几次）、`top_cross`（运行最多的 5 个非采集用户进程，含 `process`、`run_s`、`cross_pct`）、`top_lone`（最多 5 个 `[进程, 单线程叫醒次数]`）。

## 3. 指标（metrics 表的 name，每次重复一组；只对 status=ok 计算）

| name | 单位 | better | 适用 kind | 定义 |
|---|---|---|---|---|
| `fps` | fps | higher | scroll/game/video/chat | 目标进程的 actual 帧数 ÷ 重复时长 |
| `jank_pct` | % | lower | 同上 | jank 帧 ÷ 总帧；jank = `jank_type` 不是 `None`、`Buffer Stuffing`、空 |
| `frame_p50_ms` `frame_p90_ms` `frame_p95_ms` `frame_p99_ms` | ms | lower | 同上 | actual 帧时长分位（线性插值） |
| `frames_over_2vsync` `frames_over_3vsync` | count | lower | 同上 | actual 时长超过 2/3 个 vsync 周期的帧数；vsync 周期取 `1e9/refresh_hz`，没有就用 expected 时长中位数 |
| `power_avg_mw` | mW | lower | 全部 | `power_mw` 按时间加权平均 |
| `energy_mj` | mJ | lower | 全部 | `power_mw` 梯形积分 |
| `energy_per_frame_mj` | mJ | lower | scroll/game | `energy_mj ÷ 帧数` |
| `temp_<名>_peak_c` `temp_<名>_end_c` | °C | lower | 全部 | |
| `temp_<名>_rise_c_per_min` | °C/min | lower | 全部 | 首末窗口均值之差 ÷ 时长；窗口 30 s，重复短于 150 s 时取时长的五分之一 |
| `throttle_pct` | % | lower | 全部 | 任一簇 `cpu_maxfreq_c*` 低于该簇最高频的时间占比 |
| `launch_ms` | ms | lower | launch_* | 本次重复的启动耗时（多个时取中位数） |
| `retention_alive_final` | count | higher | retention | 最后一步的存活数 |
| `retention_first_kill_step` | step | higher | retention | 第一次存活数减少的步号；没有减少时为步数+1 |
| `kills` | count | lower | 全部 | kills 行数 |
| `cpu_c<id>_avg_freq_mhz` | MHz | null | 全部 | 按驻留时间加权 |
| `stability_events` | count | lower | 全部 | anr+crash+kernel_warn |

### 3.1 连跳指标（kind `launch_chain`）

「连跳帧」= 重复内桌面应用（`package`）和被点应用的帧（进程名等于包名或以 `<包名>:` 开头，或 layer 名包含包名）。「连跳启动」= 第一次点击及以后开始的、被点应用的 trace 启动。

| name | 单位 | better | 定义 |
|---|---|---|---|
| `chain_total_ms` | ms | lower | 第一次点击到最后一次连跳启动结束 |
| `chain_ttid_ms` | ms | lower | 连跳启动时长的中位数 |
| `chain_cold_launches` | count | null | 类型为 `cold` 的连跳启动数（核对每轮是不是冷启动） |
| `tap_to_frame_ms` | ms | lower | 各次点击从按下到其后第一帧连跳帧结束的时间，取中位数 |
| `anim_jank_pct` | % | lower | 连跳帧中 jank 帧占比，判定同 `jank_pct` |
| `anim_frame_p95_ms` `anim_frame_p99_ms` | ms | lower | 连跳帧时长分位 |
| `anim_frames_over_2vsync` | count | lower | 超过 2 个 vsync 周期的连跳帧数（要 `refresh_hz`） |
| `anim_longest_jank_run` | frames | lower | 按开始时间排序后最长的连续 jank 帧数 |
| `ui_runnable_ms` | ms | lower | `thread_states` 里关键线程的 Runnable 时间 |
| `ui_io_wait_ms` | ms | lower | 关键线程的不可中断（D）时间 |
| `ui_big_running_pct` | % | null | 关键线程在编号最小的簇以外运行的时间 ÷ 运行总时间 |

`launch_ms` 对 `launch_chain` 也算，但它统计 trace 里所有启动（含桌面应用自己的），优先看 `chain_ttid_ms`。

### 3.2 轻载指标（kind `idle`、`standby`）

这些指标只看轻载时电花在哪里，不改手机上的任何东西。需要 ftrace 事件 `sched/sched_switch`、`sched/sched_waking`、`power/cpu_frequency`、`power/cpu_idle`；要分出出 idle 的原因还要 `irq/irq_handler_entry`、`irq/irq_handler_exit`、`timer/hrtimer_expire_entry`、`timer/hrtimer_expire_exit`。

**调频超出量。** 按 `sched.window_ns`（meta 里没有就用 WALT 默认的 16 ms）切成绝对时间窗口。每个窗口里，一个 CPU 的工作量 = 它运行非 idle 任务期间簇频率的积分。簇的需求 = 各 CPU 工作量的最大值 ÷ 窗口长度（即这个 CPU 刚好跑满所需的频率），再 ÷ 0.8（与 schedutil 的 1.25 余量相同的 80% 目标）。所需频率 = `freqs_khz` 里不低于需求的最低档（都不够时取最高档）。簇的活跃时间（簇里至少一个 CPU 在跑任务）按（实际频率，所需频率）分箱写进 `freq_demand`；第一个频率样本之前的时间跳过。idle 时间不算，因为簇里 CPU 全部 idle 时频率高低不耗电。

**出 idle 归因。** 重复内每次 `cpu_idle` 退出，在同一个 CPU 上看它再次进 idle 前先出现的是硬中断还是任务切入。硬中断里跑了 hrtimer 回调：原因 `timer`，来源是回调函数（内核符号；trace 没有符号化时是地址）；`IPI` 中断后跟着任务：原因 `ipi`；其他硬中断：原因 `irq`，来源是中断名。没有中断、直接切入任务：原因 `ipi`（远端唤醒），来源是这个任务的唤醒者。都没有：`unknown`。`target` 是退出后第一个运行的任务，没有就是 `(none)`。

线程分组：`irq`（在中断上下文被唤醒，即 idle 任务）、`kthread:<名>`（kthreadd 的子线程，数字换成 `*`）、`app:<包名>`（进程名含点、不含斜杠，去掉 `:<子进程>` 后缀）、`proc:<名>`（其他进程，取路径最后一段）、`thread:<名>`（没有进程）、`unknown`。`task_wakeups` 按（唤醒者组，被唤醒者组）统计重复内每次变为可运行（`sched_waking`）。

| name | 单位 | better | 定义 |
|---|---|---|---|
| `freq_over_c<id>_pct` | % | lower | 实际频率高于所需频率的活跃时间 ÷ 活跃时间 |
| `freq_excess_c<id>_mhz` | MHz | lower | （实际 − 所需，负数记 0）按活跃时间的平均 |
| `cluster_c<id>_active_pct` | % | null | 簇活跃时间 ÷ 重复时长 |
| `idle_exits_per_s` `idle_exits_c<id>_per_s` | 1/s | lower | 出 idle 次数 ÷ 重复时长，全部 CPU 和按簇（只算有 cpuidle 样本的簇） |
| `task_wakeups_per_s` | 1/s | lower | `task_wakeups` 计数之和 ÷ 重复时长 |
| `ws_activations` | count | lower | `kernel_wakeups` 里 `active_count` 差值之和（任何带 `wakeup_sources` 的 kind） |
| `ws_active_s` | s | lower | `total_time_ms` 差值之和 ÷ 1000；各 source 时间重叠，可以超过重复时长 |

### 3.3 簇分布（任何 kind）

看进程在簇之间分散得多厉害，比如判断缓存感知放核值不值得做。trace 里有 `sched/sched_switch` 且 meta 至少列了两个簇的重复都算；两个同进程唤醒指标还要 `sched/sched_waking`，trace 里没有唤醒者时不算，记一条 note。大簇 = `freqs_khz` 最高档最高的簇（相同取 id 大的）。用户进程和线程不含内核线程（没有进程、pid 是 0 或 2、或父进程是 kthreadd）。采集进程（`traced_probes`、`traced`、`perfetto`、`awk`、`sleep`、`toybox`、`sh`、`cat`，按进程路径最后一段或线程名匹配，进程按主线程算）算进 `cross_pct`，不算进 `cross_top5` 和 `big_lone_wake_pct`。切片按开始时间落在重复内算。

| name | 单位 | better | 定义 |
|---|---|---|---|
| `cross_pct` | % | null | 每个用户进程的运行时间从重复开始按 100 ms 分桶；每桶取它在用得最多的簇以外的时间，对桶和进程求和 ÷ 它们的运行时间 |
| `cross_top5` | count | null | 运行时间最多的 5 个非采集用户进程里，跨簇占比（同一规则按单个进程算）≥ 15% 的个数 |
| `cross_migrations_per_s` | 1/s | null | 用户线程相邻两次运行落在不同簇的次数 ÷ 重复时长 |
| `same_proc_wakeups_per_s` | 1/s | null | 同一用户进程里两个不同线程之间的唤醒（带唤醒者、后面接着 Running 的可运行行）÷ 重复时长 |
| `same_proc_cross_pct` | % | null | 其中唤醒者所在 CPU 和被唤醒者随后运行的 CPU 分属不同簇的比例 |
| `big_wakes_per_s` | 1/s | null | 大簇某个 CPU 在上一段结束 50 µs 以后（或之前没有切片）开始运行任务，而且簇里其他 CPU 都空闲的次数 ÷ 重复时长 |
| `big_lone_wake_pct` | % | null | 用户非采集线程叫醒大簇的次数里，同进程其他线程 ±50 ms 内开始运行过、但都不在大簇的比例 |

### 3.4 futex 唤醒（有 `package` 或 trace 启动的重复）

需要 `raw_syscalls/sys_enter`、`raw_syscalls/sys_exit`，限定到 `sys_futex`（Perfetto `syscall_events: "sys_futex"`）。futex 唤醒 = 唤醒者在那一刻正处于 `sys_futex` 调用里的可运行转换；排队时间是这段可运行行的长度。目标线程 = 属于 `package` 或重复内有 trace 启动的包的进程（规则同连跳帧）的所有线程。trace 里看不出 WALT 把哪些线程当 MVP，所以数字包含 MVP 线程。重复里有 trace 启动和调度数据、整个 trace 却没有 `sys_futex` 切片时记一条 note。

| name | 单位 | better | 定义 |
|---|---|---|---|
| `futex_wakes_per_s` | 1/s | null | 重复内目标线程的 futex 唤醒次数 ÷ 重复时长 |
| `futex_queue_p95_ms` | ms | lower | 这些唤醒排队时间的 P95（线性插值） |
| `futex_main_share_pct` | % | lower | 每个被启动包的主线程（线程号等于进程号、进程名等于包名），在该包的启动区间内：属于 futex 唤醒的 `R` 行时间 ÷ 全部可运行时间（`R` 和 `R+`） |

帧的目标进程：重复有 `package` 时取该进程（`process` 名匹配或 layer 名包含包名）；没有时取除 SurfaceFlinger 外帧最多的进程。

## 4. 统计与对比

- 场景级汇总：同一 run、同一 scenario、同一 metric 的各次重复取中位数、P90，以及重复次数 n。
- A/B：差值 = 中位数(B) − 中位数(A)，95% 置信区间用自助法（分别对 A、B 有放回重采样，10000 次，固定种子 0）。相对差 = 差值 ÷ |中位数(A)|。
- 判定：置信区间不跨 0，且 |差值| 大于 A/A 噪声（给了 A/A 对照时：A/A 差值置信区间半宽的较大值；没给时为 0），按 better 方向判「变好」/「变差」，否则「无显著差异」。n < 3 时只报数不判定。
- metrics.json（也是插件 `result.json` 里 `metrics` 的来源）：每个「场景.指标」一项，取场景级中位数，名字形如 `S4.jank_pct`。

## 5. 报告

报告包括 `report/report.md` 和 PNG 图。matplotlib 用 Agg 后端绘图。

1. 首页汇总表：场景、指标、A、B、差值、95% CI、判定。
2. 时间曲线叠图：功率、机身温度、各簇频率上限，A/B 同图，每个场景取第 1 次 ok 重复。
3. 帧时间 CDF（标 1 和 2 个 vsync 线）。
4. 启动耗时箱线图（每个包一组，A/B 并排）。
5. 留存曲线。
6. 频率驻留堆叠条。
7. 能效散点：横轴 `energy_per_frame_mj`，纵轴 `frame_p95_ms`，每次重复一个点。
8. 每个有轻载数据的运行和场景：按每秒出 idle 次数排前十的（原因，来源，第一个任务）组，和活跃时间最长的十个内核 wakeup source。
9. 作废和失败的重复列表、notes。

## 6. 插件入口

`plugin.toml` 用 `exec`。`lunar plugin run device-bench <BUILD> -- ingest --raw <原始运行目录> [--compare <另一个 device-bench 插件运行目录或 out 目录>] [--aa <A/A 对照 out 目录>]`：入库到插件运行目录（data.sqlite、metrics.json、report/），写 `result.json`。checks：`raw.valid`（契约校验）、`iterations.ok_ratio`（ok 重复占比 ≥ 80%）、`stability`（`stability_events` 全为 0）。任一 fail → `failed`、退出 3；参数或原始目录不合契约 → 退出 4；内部错误 → 1。`meta.kernel.build_id` 与上下文的构建 id 不同时只写 note，不判失败（原厂内核没有构建 id）。

同一套功能也能脱离 lunar 用：`python3 -m device_bench {synth,ingest,report}`。
