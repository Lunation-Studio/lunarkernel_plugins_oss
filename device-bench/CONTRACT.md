# device-bench host contract v1

Chinese copy: [CONTRACT.zh-CN.md](CONTRACT.zh-CN.md).

`device-bench` runs on the host. It imports data collected on the phone, computes metrics and statistics, and generates reports. The collector must supply a raw run directory in the format defined in section 1.

## 1. Raw run directory (written by the collector, read-only on the host)

```
<raw>/
  meta.json
  iterations.json
  raw/<scenario>-<rep>.perfetto-trace[.zst]
  raw/<scenario>-<rep>.samples.csv[.zst]
  raw/logcat.txt[.zst], raw/dmesg.txt[.zst] (optional)
```

All timestamps are in nanoseconds on the phone's `CLOCK_BOOTTIME` clock (the default Perfetto trace clock).

### meta.json

```json
{
  "schema_version": 1,
  "kind": "device-bench-raw",
  "created_utc": "2026-11-20T03:00:00Z",
  "device": {"model": "popsicle", "serial_hash": "first 12 characters of sha256", "fingerprint": "...", "soc": "sm8850"},
  "kernel": {"label": "lunar-6.12-sched1", "uname": "...", "build_id": "lunar build id or null", "stock": false, "boot_sha256": "..."},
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

Multiply the current by `current_sign` so that positive values indicate discharge. Treat missing fields as null without raising an error. `sched.window_ns` is the scheduler load window used for the frequency overshoot (section 3.2); without it, 16 ms (WALT's default) is used.

### iterations.json

Each element of the array describes one repetition:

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

- `kind` is one of `idle` (S0), `launch_cold` (S1), `launch_warm` (S2), `retention` (S3), `scroll` (S4), `video` (S5), `game` (S6), `stress` (S7), `standby` (S8), `launch_chain` (L3: a scripted chain of cold launches that interrupts each launch animation with the home gesture, see section 3.1), or `chat` (C1: typing into an open conversation of `package` and scrolling its history; nothing is sent).
- `status` is `ok` / `failed` / `void` (invalidated, for example, if the temperature exceeds the limit during the repetition). Record the reason in `reason`. Ingest repetitions with a status other than `ok` and exclude them from metric statistics.
- `trace`, `samples`, `marks`, `wakeup_sources`, `package`, `launches`, `retention`, and `stability` are optional. `wakeup_sources` is a relative path to a snapshot of the kernel wakeup sources (section 1.2). `marks` is a relative path to a JSON Lines file of input marks (section 1.1); `launch_chain` repetitions need it, and use `package` for the home app. `launches` contains the results of `am start -W`. Use launch data from the trace when available and fall back to `launches` otherwise.

### marks.jsonl

One JSON object per line, written by the touch replay tool when it injects input. `type` is `tap`, `swipe`, or `mark`; `label` is a string; `down_ns` (finger down, or the time of a plain mark) and the optional `up_ns` are `CLOCK_BOOTTIME` nanoseconds. Other fields (`x`, `y`, `x2`, `y2`) are ignored. A tap labeled `tap:<package>` starts a launch of that package; `begin` and `end` marks bound the chain.

```json
{"type":"tap","label":"tap:com.example.app","x":300,"y":2500,"down_ns":1183068461800,"up_ns":1183108453135}
```

### wakeup.csv

Kernel wakeup sources (`/sys/class/wakeup/wakeup*/`), read once just before `start_ns` and once just after `end_ns`. The header is `phase,name,active_count,event_count,wakeup_count,expire_count,total_time_ms,prevent_suspend_time_ms`; `phase` is `start` or `end`, the other columns are the sysfs files of the same names. Sources that share a name are summed; a name missing at the start counts from zero, and a name whose counters went backwards is dropped.

```text
phase,name,active_count,event_count,wakeup_count,expire_count,total_time_ms,prevent_suspend_time_ms
start,alarmtimer,12,12,3,0,451,0
end,alarmtimer,15,15,4,0,602,0
```

### samples.csv

The table uses long format with the header `ts_ns,signal,value`. Signal names appear below.

| signal | Unit | Description |
|---|---|---|
| `bat_current` | `current_unit` in meta | Raw value, converted on ingest |
| `bat_voltage` | `voltage_unit` in meta | Same as above |
| `temp_<name>` | Millidegrees Celsius (raw sysfs value) | `<name>` is a key in meta `thermal_zones`, for example `temp_skin` |
| `cpu_maxfreq_c<id>` | kHz | `scaling_max_freq` for each cluster (to detect thermal throttling) |
| `cooling_<name>` | Level | cooling device `cur_state` |
| `gpu_freq` | Hz | kgsl |
| `gpu_busy` | % | kgsl |
| `mem_available` | kB | `/proc/meminfo` |
| `psi_<cpu\|memory\|io>_some_avg10` | % | `/proc/pressure/*` |

Ingest unrecognized signals as-is.

## 2. data.sqlite (written by the host)

```sql
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);           -- schema_version, framework_version, raw meta.json text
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

Check that `marks`, `startups`, and `thread_states` exist before querying them in a version 1 database. `marks` stores the repetition's collector marks. `startups` stores the start time of each launch in the trace. Only `launch_chain` fills `thread_states`. It totals time within the repetition by process, thread (`main` for the main thread), state group (`running`, `runnable`, `io`, `sleep`), and cluster (running only). It covers the main threads and the `RenderThread`, `RenderEngine`, `android.anim`, and `android.display` threads of the home app, the tapped packages, `surfaceflinger`, and `system_server`.

On ingest, convert `series` signals to `power_mw` (current × voltage, positive values indicate discharge) and `temp_<name>_c` (degrees Celsius). Keep all other signals as-is. Also retain the raw `bat_current` and `bat_voltage` signals.

Ingest fills `freq_demand`, `wake_sources`, and `task_wakeups` only for `idle` and `standby` repetitions with scheduler or cpuidle data in the trace (section 3.2). For any kind, `kernel_wakeups` stores per-name deltas when the repetition supplies `wakeup_sources` snapshots.

The meta keys `iteration.<id>.placement` and `iteration.<id>.futex` store the JSON results of sections 3.3 and 3.4. Both hold `values` (the metrics). Placement also holds `big_cluster`, `big_wake_classes` (counts of `kthread`, `collector`, `proc_on_big`, `lone`, `proc_only_this_thread`), `top_cross` (the five busiest non-collector user processes with `process`, `run_s`, `cross_pct`), and `top_lone` (up to five `[process, lone wakes]` pairs).

## 3. Metrics (name in the metrics table, one set per repetition, calculated only for status=ok)

| name | Unit | better | Applicable kind | Definition |
|---|---|---|---|---|
| `fps` | fps | higher | scroll/game/video/chat | Target process's actual frame count ÷ repetition duration |
| `jank_pct` | % | lower | Same as above | jank frames ÷ total frames. A frame counts as jank if `jank_type` is neither `None` nor `Buffer Stuffing` and is nonempty |
| `frame_p50_ms` `frame_p90_ms` `frame_p95_ms` `frame_p99_ms` | ms | lower | Same as above | Percentiles of actual frame durations (linear interpolation) |
| `frames_over_2vsync` `frames_over_3vsync` | count | lower | Same as above | Count of frames whose actual duration exceeds 2 or 3 vsync periods, respectively. Use `1e9/refresh_hz` as the vsync period, or the median expected duration if `refresh_hz` is unavailable |
| `power_avg_mw` | mW | lower | All | Time-weighted average of `power_mw` |
| `energy_mj` | mJ | lower | All | Trapezoidal integral of `power_mw` |
| `energy_per_frame_mj` | mJ | lower | scroll/game | `energy_mj ÷ frame count` |
| `temp_<name>_peak_c` `temp_<name>_end_c` | °C | lower | All | |
| `temp_<name>_rise_c_per_min` | °C/min | lower | All | Difference between the final and initial window means ÷ duration. Use a 30 s window, or one-fifth of the repetition duration if it is shorter than 150 s |
| `throttle_pct` | % | lower | All | Percentage of time when any cluster's `cpu_maxfreq_c*` is below that cluster's maximum frequency |
| `launch_ms` | ms | lower | launch_* | Launch time for the repetition (the median if there are multiple launches) |
| `retention_alive_final` | count | higher | retention | Number still alive at the final step |
| `retention_first_kill_step` | step | higher | retention | Step number of the first decrease in the alive count, or the number of steps + 1 if the count never decreases |
| `kills` | count | lower | All | Number of kills rows |
| `cpu_c<id>_avg_freq_mhz` | MHz | null | All | Weighted by residency time |
| `stability_events` | count | lower | All | anr+crash+kernel_warn |

### 3.1 Launch chain metrics (kind `launch_chain`)

"Chain frames" are the frames of the home app (`package`) and of the tapped packages (process name equal to the package or starting with `<package>:`, or a layer name containing it) inside the repetition. "Chain launches" are trace startups of tapped packages that begin at or after the first tap.

| name | Unit | better | Definition |
|---|---|---|---|
| `chain_total_ms` | ms | lower | First tap to the end of the last chain launch |
| `chain_ttid_ms` | ms | lower | Median duration of the chain launches |
| `chain_cold_launches` | count | null | Chain launches whose type is `cold` (to check that the rounds were cold) |
| `tap_to_frame_ms` | ms | lower | Median over taps of the time from finger down to the end of the first chain frame that starts after it |
| `anim_jank_pct` | % | lower | Jank chain frames ÷ chain frames, with the jank rule of `jank_pct` |
| `anim_frame_p95_ms` `anim_frame_p99_ms` | ms | lower | Percentiles of chain frame durations |
| `anim_frames_over_2vsync` | count | lower | Chain frames longer than 2 vsync periods (needs `refresh_hz`) |
| `anim_longest_jank_run` | frames | lower | Longest run of consecutive jank chain frames in start order |
| `ui_runnable_ms` | ms | lower | Runnable time of the key threads in `thread_states` |
| `ui_io_wait_ms` | ms | lower | Uninterruptible (D) time of the key threads |
| `ui_big_running_pct` | % | null | Running time of the key threads outside the lowest-numbered cluster ÷ their running time |

`launch_ms` also applies to `launch_chain`, but it counts every launch in the trace, including the home app's; prefer `chain_ttid_ms`.

### 3.2 Light-load metrics (kinds `idle` and `standby`)

These measure where light-load energy goes; they do not change anything on the device. They need the ftrace events `sched/sched_switch`, `sched/sched_waking`, `power/cpu_frequency`, and `power/cpu_idle`; the cause of an idle exit also needs `irq/irq_handler_entry`, `irq/irq_handler_exit`, `timer/hrtimer_expire_entry`, and `timer/hrtimer_expire_exit`.

**Frequency overshoot.** Time is cut into absolute windows of `sched.window_ns`. In each window, a CPU's work is the integral of the cluster frequency over the time it ran a task other than idle. The demand of the cluster is the largest work of its CPUs divided by the window length (the frequency at which that CPU would have been fully busy), divided by 0.8 (the same 80% target as schedutil's 1.25 margin). The needed frequency is the lowest OPP in `freqs_khz` at or above the demand (the highest OPP if none is). Cluster active time (when at least one of its CPUs ran a task) is binned by (actual frequency, needed frequency) into `freq_demand`; time before the first frequency sample is skipped. Idle time does not count, because a cluster's frequency does not cost energy while every CPU in it is idle.

**Idle exits.** Each `cpu_idle` exit inside the repetition is attributed on its CPU to the first of these before the CPU enters idle again: a hard IRQ, or a task switched in. A hard IRQ with an hrtimer callback inside it gives cause `timer` and the callback (a kernel symbol, or its address when the trace is not symbolized) as source; the `IPI` interrupt followed by a task gives cause `ipi`; any other IRQ gives cause `irq` and the IRQ name. A task without an IRQ before it gives cause `ipi` (a remote wakeup) with the task's waker as source. Neither gives cause `unknown`. `target` is the first task that ran after the exit, or `(none)`.

Threads are grouped as `irq` (woken from interrupt context, the idle task), `kthread:<name>` (children of kthreadd, digits replaced by `*`), `app:<package>` (a process name containing a dot and no slash, without the `:<subprocess>` suffix), `proc:<name>` (other processes, path basename), `thread:<name>` (no process), or `unknown`. `task_wakeups` counts every runnable transition (`sched_waking`) inside the repetition by (waker group, wakee group).

| name | Unit | better | Definition |
|---|---|---|---|
| `freq_over_c<id>_pct` | % | lower | Active time with actual frequency above the needed frequency ÷ active time |
| `freq_excess_c<id>_mhz` | MHz | lower | Mean of (actual − needed, or 0) over active time |
| `cluster_c<id>_active_pct` | % | null | Cluster active time ÷ repetition duration |
| `idle_exits_per_s` `idle_exits_c<id>_per_s` | 1/s | lower | Idle exits ÷ repetition duration, all CPUs and per cluster (only clusters with cpuidle samples) |
| `task_wakeups_per_s` | 1/s | lower | Rows of `task_wakeups` summed ÷ repetition duration |
| `ws_activations` | count | lower | Sum of `active_count` deltas in `kernel_wakeups` (any kind with `wakeup_sources`) |
| `ws_active_s` | s | lower | Sum of `total_time_ms` deltas ÷ 1000; sources overlap, so this can exceed the duration |

### 3.3 Cluster placement (any kind)

These numbers show how much processes spread over clusters, for example to decide whether cache-aware placement is worth building. They are computed for every repetition whose trace has `sched/sched_switch` and whose meta lists at least two clusters; the two same-process wakeup metrics also need `sched/sched_waking` and are left out, with a note, when the trace has no waker. The big cluster is the one with the highest top frequency in `freqs_khz` (on a tie, the higher id). User processes and threads leave out kernel threads (no process, pid 0 or 2, or a child of kthreadd). Collector processes (`traced_probes`, `traced`, `perfetto`, `awk`, `sleep`, `toybox`, `sh`, `cat`, matched on the process basename or the thread name; a process uses its main thread) count in `cross_pct` but not in `cross_top5` or `big_lone_wake_pct`. A slice counts when it starts inside the repetition.

| name | Unit | better | Definition |
|---|---|---|---|
| `cross_pct` | % | null | Each user process's running time is cut into 100 ms buckets from the repetition start. In each bucket, take the time outside the cluster it used most; sum over buckets and processes and divide by their running time |
| `cross_top5` | count | null | How many of the five non-collector user processes with the most running time have a cross share (the same rule for one process) of at least 15% |
| `cross_migrations_per_s` | 1/s | null | Consecutive running slices of a user thread on different clusters ÷ repetition duration |
| `same_proc_wakeups_per_s` | 1/s | null | Wakeups (a runnable row with a waker, followed by Running) between two different threads of the same user process ÷ repetition duration |
| `same_proc_cross_pct` | % | null | Share of those wakeups where the waker's CPU and the CPU the wakee then runs on are in different clusters |
| `big_wakes_per_s` | 1/s | null | A CPU of the big cluster starts a task more than 50 µs after its previous slice ended (or with no previous slice) while every other CPU of the cluster is idle ÷ repetition duration |
| `big_lone_wake_pct` | % | null | Share of the big-cluster wakes of user, non-collector threads where other threads of the same process started running within ±50 ms, but none of them on the big cluster |

### 3.4 Futex wakeups (repetitions with `package` or trace startups)

These need `raw_syscalls/sys_enter` and `raw_syscalls/sys_exit` limited to `sys_futex` (Perfetto `syscall_events: "sys_futex"`). A futex wakeup is a runnable transition whose waker was inside a `sys_futex` call at that moment; its queue time is the length of that runnable row. The target threads are all threads of the processes that belong to `package` or to a package with a trace startup in the repetition (the same rule as chain frames). The trace does not show which threads WALT treats as MVP, so the numbers include MVP threads. A repetition with trace startups and scheduler data in a trace without any `sys_futex` slice gets a note.

| name | Unit | better | Definition |
|---|---|---|---|
| `futex_wakes_per_s` | 1/s | null | Futex wakeups of target threads inside the repetition ÷ repetition duration |
| `futex_queue_p95_ms` | ms | lower | P95 of their queue times (linear interpolation) |
| `futex_main_share_pct` | % | lower | For the main thread of each started package (thread id equal to process id, process name equal to the package), inside that package's startups: time of `R` rows that are futex wakeups ÷ all runnable time (`R` and `R+`) |

For frame metrics, if the repetition specifies `package`, select the matching process (the `process` name matches or the layer name contains the package name). Otherwise, select the process with the most frames, excluding SurfaceFlinger.

## 4. Statistics and comparisons

- For each run, scenario, and metric, report the median and P90 across repetitions and the number of repetitions n.
- For A/B, difference = median(B) − median(A). Compute the 95% confidence interval by bootstrapping (resample A and B separately with replacement, 10000 times, with a fixed seed of 0). Relative difference = difference ÷ |median(A)|.
- If the confidence interval does not cross 0 and |difference| exceeds the A/A noise (the larger half-width of the A/A difference confidence interval if an A/A comparison is supplied, or 0 otherwise), classify the result as "better" or "worse" according to the direction specified by better. Otherwise, report "no significant difference". When n < 3, report only the numbers and omit the classification.
- metrics.json (also the source of `metrics` in the plugin's `result.json`) contains one entry per "scenario.metric". Each entry uses the scenario-level median and a name such as `S4.jank_pct`.

## 5. Reports

The report consists of `report/report.md` and PNG plots rendered with matplotlib's Agg backend.

1. Front-page summary table with scenario, metric, A, B, difference, 95% CI, and classification.
2. Overlaid time-series plots for power, skin temperature, and each cluster's frequency cap. Plot A/B together using the first ok repetition of each scenario.
3. Frame time CDF with lines at 1 and 2 vsync periods.
4. Launch time box plots (one group per package, with A/B side by side).
5. Retention curves.
6. Stacked frequency residency bars.
7. Energy efficiency scatter plot with `energy_per_frame_mj` on the x-axis, `frame_p95_ms` on the y-axis, and one point per repetition.
8. For each run and scenario with light-load data, the ten largest (cause, source, first task) groups by idle exits per second and the ten kernel wakeup sources with the most active time.
9. List of void and failed repetitions, plus notes.

## 6. Plugin entry point

`plugin.toml` uses `exec`. Run `lunar plugin run device-bench <BUILD> -- ingest --raw <raw run directory> [--compare <another device-bench plugin run directory or out directory>] [--aa <A/A comparison out directory>]` to ingest data into the plugin run directory (data.sqlite, metrics.json, report/) and write `result.json`. The checks are `raw.valid` (contract validation), `iterations.ok_ratio` (≥ 80% of repetitions are ok), and `stability` (all `stability_events` are 0). If any check reports fail, set the status to `failed` and exit with 3. Exit with 4 if the arguments or raw directory violate the contract. Exit with 1 on an internal error. If `meta.kernel.build_id` differs from the context's build id, record only a note and allow the run to pass (stock kernels have no build id).

To use the same functionality without lunar, run `python3 -m device_bench {synth,ingest,report}`.
