# Share one Mac between people and agents

This page explains what apple-kit does so that several people and coding
agents can use one Mac at the same time, and what you see when you reach a
limit. It is for anyone whose command waited, was blocked, or was paused.

The checks that make a command wait before heavy work are called host limits.
They run on the Mac. If you reach the Mac over SSH, read
[REMOTE.md](REMOTE.md) first.

## What is shared and what is not

Load, memory pressure and free disk space are measured for the whole machine.

Build slots, simulator locks and the host guard's state are files under
`~/Library/Caches/apple-kit/`. **They are shared only between callers that use
the same macOS account.** Two accounts on one Mac do not see each other's
build slots or simulator locks.

## Host limits

Set these variables on the Mac. SSH forwarding does not carry environment
variables from the client.

| Variable | Default | Effect |
|---|---|---|
| `KIT_APPLE_ADMIT_WAIT` | `600` | Seconds a command waits for the Mac to have room before it is blocked. |
| `KIT_APPLE_BUILD_SLOTS` | `1` | Builds that may run at once. |
| `KIT_APPLE_BUILD_JOBS` | From memory and cores | Value of `-jobs` given to `xcodebuild`. |
| `KIT_APPLE_MAX_SIMS` | `2` | Simulators that may be booted at once. |
| `KIT_APPLE_MIN_FREE_GIB` | `30` | Free disk space, in GiB, below which heavy work waits. |
| `KIT_APPLE_DISK_PATH` | `/` | Volume whose free space is measured. |

The default for `KIT_APPLE_BUILD_JOBS` is one job per 6 GiB of memory, at
most the core count minus 2 and at least 2.

The three count variables (`KIT_APPLE_BUILD_SLOTS`, `KIT_APPLE_BUILD_JOBS`,
`KIT_APPLE_MAX_SIMS`) have a minimum of 1. If one is set to something that is
not a whole number, the default is used. `KIT_APPLE_ADMIT_WAIT` and
`KIT_APPLE_MIN_FREE_GIB` accept decimals. If one of those is set to something
that is not a number, the command fails with a Python `ValueError`.

The [host guard](#host-guard) has two thresholds of its own, described in its
section.

To see the current state, run this on the Mac.

```sh
apple host status
```

The `status` line reports the 1-minute load against the core count, the
memory pressure level, `admitting` or `busy:` with a reason, whether the host
guard is running, and the `-jobs` value. With `--json`, the stage data also
holds `build_slots`, `max_sims` and any pending device work.

### When a command waits

These commands check the host limits before they start heavy work.

| Command | Checks |
|---|---|
| `apple sim boot` | Simulator cap, then room on the Mac |
| `apple sim build-run` | Room on the Mac, then a build slot |
| `apple mac build`, `apple mac deploy` | Room on the Mac, then a build slot |
| `apple device deploy` | Room on the Mac, then a build slot |
| `apple toolchain typecheck --app` | Room on the Mac, then a build slot |
| `apple exec` with a build command | Room on the Mac, then a build slot |

For `apple exec`, a build command is one whose text contains `xcodebuild`,
`swift build`, `swift test` or `xcodegen`.

The Mac has room when none of these is true. The text after each is the
reason you see.

| Condition | Reason text |
|---|---|
| The 1-minute load is at least 3 times the core count | `load1=<load> >= <limit>` |
| Memory pressure is critical | `memory pressure critical` |
| The host guard has builds paused | `host guard has <n> build processes paused` |
| Free disk space is below the floor | `disk free=<x> GiB < <floor> GiB floor` |
| Free disk space cannot be measured | `disk space unreadable (<error>)` |

The load threshold of 3 times the core count is fixed. No variable changes it.

While a command waits, it prints this line on stderr at the start and then
every 60 seconds.

```text
[apple] waiting for the Mac: <reason> (<elapsed>s of <limit>s; exits 2 blocked host_overloaded at the limit)
```

It checks again every 15 seconds. When `KIT_APPLE_ADMIT_WAIT` seconds have
passed, the stage is blocked and the command exits 2. The stage detail reads
as follows.

```text
host_overloaded: <what> not started after <limit>s: <reason>
```

Blocked means the Mac was not ready. It does not mean your code failed. Run
the command again later, or raise `KIT_APPLE_ADMIT_WAIT`.
[CONTRACT.md](CONTRACT.md#exit-codes) defines the exit codes.

## Build slots

A build slot is permission to run one build. With the default of one slot,
builds from all callers in the account run one at a time.

A build that holds a slot runs at utility priority, through
`/usr/sbin/taskpolicy`. apple-kit adds `-jobs` to an `xcodebuild` command
unless the command already sets it.

Waiters are served in arrival order. A newcomer cannot overtake a build that
is already waiting. There is one exception: `apple device deploy` goes ahead
of all other waiters, and other waiters hold back while a physical device
build is pending. Their reason reads `deferred for physical device`.

A waiter that dies leaves the queue. It does not hold up the others.

While a command waits for a slot, it prints this line on stderr at the start
and then every 60 seconds.

```text
[apple] <what> waiting for a build slot: <reason> (<elapsed>s of 3600s; exits 2 blocked build_slot_busy at the limit)
```

The reason names the holder as `held by pid=<pid> since=<time> what=<what>`.
If others are ahead of you, it starts with `<n> earlier waiter(s) queued`.

After 3600 seconds the stage is blocked and the command exits 2, with a detail
that starts `build_slot_busy:`. No variable changes this limit.

Scenario and agent runs also give way to device work. Between steps, a run
stops with a blocked stage that starts `device_priority_yield:` if a physical
device build is pending.

## Simulator cap

`apple sim boot` does not boot a simulator while `KIT_APPLE_MAX_SIMS` others
are booted and in use. The default of 2 fits an iPhone and its paired watch.
No other command enforces the cap. Xcode, `simctl` and other tools can still
boot more.

`apple sim boot` does the following when the simulator is not already booted.

1. It counts the other booted simulators. If booting one more would pass the
   cap, it shuts down idle ones until the new one fits. A simulator is idle
   when no apple-kit command holds its lock. The receipt lists the UDIDs it
   stopped under `stopped_idle_sims`.
2. If the idle ones are not enough, because the others are in use, the stage
   is blocked with this detail and the simulator is not booted. Idle
   simulators that were already shut down stay shut down.

   ```text
   sim_cap: <n> other simulators booted and in use (KIT_APPLE_MAX_SIMS=<cap>)
   ```

3. It waits for room on the Mac, as described in
   [When a command waits](#when-a-command-waits).
4. It boots the simulator and waits until it is ready. You should see
   `booted; bootstatus ready`.

**Booting a simulator can shut down another person's idle simulator.** Their
next command reports that the simulator is not booted, and they run
`apple sim boot` again.

Each `sim` command that changes a simulator holds that simulator's lock while
it runs. A second command on the same simulator waits up to 600 seconds, then
is blocked with a detail that starts `lock 'sim:<udid>' busy`. `apple sim ui`
and `apple sim verify-binary` do not take the lock.

## Disk floor

Heavy work waits while the volume at `KIT_APPLE_DISK_PATH` has less than
`KIT_APPLE_MIN_FREE_GIB` GiB free. The wait follows the same rules as any
other host limit, and the reason reads
`disk free=<x> GiB < <floor> GiB floor`.

apple-kit does not delete anything to make space. Free space on the Mac, or
lower the floor.

## Host guard

The host limits only stop new work from starting. The host guard acts on work
that is already running. It is a background agent for one macOS account that
samples the Mac every 10 seconds.

The guard counts the Mac as hot when the 1-minute load is at least 5 times
the core count, or memory pressure is critical. It counts the Mac as calm
when the load is at most 2 times the core count and memory pressure is below
critical. Between the two, the Mac is neither.

A hot spell starts at the first hot sample. It ends only when the Mac has been
calm for 60 seconds without a break. Samples that are neither hot nor calm
keep the spell open, and its clock keeps running.

| Time | The guard |
|---|---|
| 30 seconds into a hot spell | Pauses build processes with `SIGSTOP`. |
| 180 seconds into a hot spell | Runs `xcrun simctl shutdown all`, once per spell. |
| 900 seconds into a hot spell | Kills the builds it paused, once per spell. |
| Calm for 60 seconds | Resumes the builds it paused and ends the spell. |

The guard takes the first three actions only on a sample that is hot. After
the first pause, each later hot sample in the spell also pauses any new build
processes.

**The guard pauses and kills by process name, not by who started the
process.** It acts on any `xcodebuild`, Swift compiler, `clang`, linker,
asset tool or `xcodegen` process that the account may signal, including a
build that Xcode started.

A paused build looks hung. New heavy work waits with the reason
`host guard has <n> build processes paused` until the guard resumes them.

The guard also checks once a minute for simulator processes that remain when
no simulator is running, and kills them.

If the guard is stopped or restarted, it resumes the builds it paused.

### Install and inspect the guard

The guard needs a GUI session. Run these on the Mac.

```sh
apple host install-guard
apple host status
```

After the first command, the `install-guard` stage shows the path of the
agent's property list, under `~/Library/LaunchAgents/`. After the second, the
`status` line should say `guard running`. It says `guard NOT running` when
the guard has not written its state in the last 120 seconds.

The guard logs each action to `~/Library/Logs/apple-kit/hostguard.log`.

`apple host uninstall-guard` stops the guard and removes the property list.

The guard reads its two load multipliers from `KIT_HOSTGUARD_HOT` (default
`5`) and `KIT_HOSTGUARD_CALM` (default `2`) when it starts. Exporting them in
a shell does not change an installed guard. The installed agent does not
inherit your shell's environment, its property list sets no variables, and
apple-kit has no command that sets them for it.

## GUI session and broker

A GUI session is a logged-in desktop session on the Mac.
`apple toolchain setup`, the host guard and UI automation need one. So does
`apple exec`, unless you pass `--via direct`. A command that arrives over SSH
starts outside it.

The broker is a background agent that runs inside the GUI session. It accepts
a command from a caller outside the session, runs it, and returns the exit
code and output. It listens on a socket that only the account can open.

`apple exec` runs one command inside the GUI session.

```sh
apple exec -- xcrun simctl list devices
```

You should see a `run` stage with `rc=0`, then the command's output. The
detail also names the route that was used.

| Route | When it is used |
|---|---|
| `direct` | The caller is already inside the GUI session. |
| `broker` | The broker is running. |
| `oneshot` | The broker is not running. apple-kit starts a single job in the GUI session for this command. |

`--via` forces a route. `--timeout` sets the limit in seconds. The default is
900. A command that passes it is stopped.

To check the session and the broker, run this.

```sh
apple exec --status
```

The `status` stage reads `broker up` or
`broker down (one-shot fallback active)`. To install or reload the broker,
run `apple exec --install-broker` on the Mac.

### When the broker is unavailable

Commands still work through the `oneshot` route, as long as there is a GUI
session.

The one-shot job writes the request, including any `--env` values, to files
in `~/Library/Caches/apple-kit/oneshot`. Only the account can read them, and
apple-kit deletes them when the job ends. Receipts record the names of `--env`
variables and never their values.

### When there is no GUI session

If nobody is logged in at the Mac's screen, the stage is blocked with this
detail.

```text
no GUI (Aqua) session for uid <uid>; log in at the console or use --via direct
```

Log in at the Mac and run the command again. `--via direct` runs the command
from the calling process instead, without entering the GUI session.

## Kit simulators

The Kit simulators are three simulators that apple-kit creates and uses by
default. Each has a role, and the `--sim` option accepts the role name.

| Role | Simulator name |
|---|---|
| `iphone` | `kit-iphone` |
| `ipad` | `kit-ipad` |
| `watch` | `kit-watch` |

`--sim` defaults to `iphone`. It also accepts the exact name or the UDID of
any other simulator.

To create the Kit simulators, run this on the Mac.

```sh
apple toolchain setup
```

It creates each simulator that is missing and pairs `kit-watch` with
`kit-iphone`. It needs a GUI session. If two simulators share a Kit name, it
stops and asks you to rename one. `apple toolchain doctor` reports on the
simulators and never creates, boots, pairs or deletes one.

If a Kit simulator is missing, `sim` commands are blocked with this detail.

```text
simulator 'kit-iphone' unavailable; run `apple toolchain setup`
```

The Kit simulators are shared. Everyone who uses the default `--sim` in one
account drives the same `kit-iphone`, one command at a time. `apple sim erase`
works only on simulators whose names start with `kit-`, and it wipes the
simulator for everyone.
