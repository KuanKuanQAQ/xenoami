# LKL-under-EVL 代码改动、合并修复与验证说明

> 对照提交：
> - `lkl`：`9a6e316d6`（`lkl-evl init`）
> - `linux-evl`：`a20185c9e`（`lkl-evl init`）、`1a5eb1f35`（合并 `test_factory` 并修复 `-Werror`）
> - 超级仓库 `xenoami`：`340f1af`（`lkl-evl init`）、`45fc45a`（合并 `test_factory`）

## 1. 代码改动清单

### 1.1 `linux-evl` 子仓库

#### EVL 独立内存空间
- `include/evl/memory.h`、`kernel/evl/memory.c`
  - 新增 `struct evl_mem_region` 与 16 槽统一登记表 `evl_mem_regions[]`。
  - 实现 `evl_mem_alloc_region()`（单段连续页对齐 `alloc_page + vmap`，头部元数据页内嵌 `struct page **`）、`evl_mem_alloc_guarded_slots()`（多槽独立 `vmap` 自带 4KB 保护页）、`evl_mem_free_region()`、`evl_mem_register_region()`、`evl_mem_for_each_region()`、`evl_mem_seal_boot_alloc()`。
  - 新增 `evl_init_heap_in_region()`（头部切分 `pagemap`，消除 `kzalloc` 依赖），将 `evl_system_heap` 迁移为 `EVL_MEM_SYSTEM_HEAP`（`private`），并将 `evl_shared_heap` 登记为 `EVL_MEM_SHARED_HEAP`（`shared`）。

#### EVL OOB 线程池与切栈汇编
- `include/evl/lkl_pool.h`、`kernel/evl/lkl_pool.c`
  - 实现 32 槽预注册 OOB 线程池（`evl-lkl-0..31`，`FIFO prio = 1`），控制块分配自 `EVL_MEM_LKL_HOST_HEAP`，每槽绑定 1 块带 4KB 保护页的 64KB 独立栈与栈底 64 位金丝雀。
  - 实现非阻塞 `evl_lkl_pool_spawn()`（池空返回 `0`）、`evl_lkl_pool_exit()`（经 `exit_jb` 切回原 16KB 栈）、`evl_lkl_pool_join()`（`evl_wait_queue join_wq` + 永不清零单调 `done_gen`，安全支持并发 join、迟到 join 与槽位复用）、`evl_lkl_pool_self()`、`evl_lkl_pool_is_sealed()`（封锁后 `evl_lkl_pool_init()` 返回 `-EPERM`）及 `evl_lkl_pool_active_count()`。
- `kernel/evl/lkl_jmpbuf.S`
  - 实现 x86_64 汇编 `evl_lkl_setjmp`、`evl_lkl_longjmp`、`evl_lkl_call_on_stack` 与 `evl_lkl_jmp_buf_set`（`OBJECT_FILES_NON_STANDARD` 跳过 objtool 栈帧检查）。
- `include/evl/thread.h`、`kernel/evl/thread.c`
  - `struct evl_thread` 增加 `lkl_worker` 与 `lkl_tls[EVL_LKL_MAX_TLS_KEYS]`，并在 `evl_init_thread()` 清零。
  - 新增 `evl_kthread_seal_boot_alloc()` / `evl_kthread_boot_is_sealed()`，在 `_evl_run_kthread()` 与 `__evl_run_kthread()` 入口强制执行封锁检查（封锁后返回 `-EPERM`，避免再次调用 `kvasprintf` / `kthread_run`）。

#### LKL 宿主适配、启动集成与自检
- `include/evl/lkl.h`、`kernel/evl/lkl_host.c`
  - 实现全量 42 字段 `evl_lkl_host_ops`。
  - 预建池外 `evl-lkl-boot`（`prio = 1`，64KB 栈）与 `evl-lkl-timer`（`prio = 2`，64KB 栈），以及显式开启 `evl.lkl_selftest=1` 时的 2 条 16KB 栈辅助线程 `evl-lkl-test-0/1`（`lkl_selftest` 默认关闭，避免默认启动期在活内核上执行池耗尽测试）。
  - 在 `lkl_start_kernel()` 前同步封锁线程池、EVL kthread 创建与内存分配（`evl_lkl_pool_seal()` + `evl_kthread_seal_boot_alloc()` + `evl_mem_seal_boot_alloc()`）。
  - 提供 30s 启动/停机超时防护与 `lkl_parked` 状态（`evl_lkl_is_parked()`，`evl_lkl_cleanup()` 返回 `int`）：若启动超时、halt 超时、或停机宽限窗口后仍有活跃 pool worker / `lkl_timer_busy` 未退出 64KB 栈，则置 `lkl_parked = true` 并跳过 R2–R4（不调用 `evl_stop_kthread()`，不释放栈/堆/RAM）。
  - 内置 6 项启动边界自检（内存与 PFN 往返、三重封锁拒绝、定时器大 delta 钳位与武装态 `timer_free`、线程池未 join/复用/并发 join/耗尽、LKL `getpid` 系统调用、34 块栈金丝雀校验）。
- `kernel/evl/init.c`、`kernel/evl/Kconfig`、`kernel/evl/Makefile`
  - 在 `evl_late_init_factories()` 之后、`evl_net_init()` 之前接入 `evl_lkl_init()`；若 `evl_lkl_init()` 或 `evl_lkl_cleanup()` 进入 `evl_lkl_is_parked()` 状态，`init_core()` 跳至 `out_parked` 跳过 factory / dovetail / 调度器 / OOB stage 拆除，防止活着的 LKL 线程触发 UAF。
- `kernel/evl/factory_lkl.c`
  - 修复 `register_owned_element()` 中 `EVL_MM_INIT_BIT` 判断反转缺陷（由 `test_bit` 改为 `!test_bit`），确保 `__EVL_CLONE_OWNED` 元素正确挂入 `oob_mm_state->elements` 并随创建者 mm 退出释放引用。

### 1.2 `lkl` 子仓库

- `arch/lkl/kernel/evl_glue.c`、`arch/lkl/Makefile`
  - 新增并导出 `lkl_evl_selftest(unsigned long ram_start, unsigned long ram_end)`，在 LKL 内核态校验 `kmalloc(256)`、`alloc_pages(GFP_KERNEL, 3)` 严格落于 EVL 预留 RAM 且 `page_to_virt(virt_to_page(p)) == p`，并实测 `msleep(20)`。
- `arch/lkl/include/asm/syscalls.h`、`arch/lkl/kernel/syscalls.c`
  - 提供 `lkl_call_in_host_ctx()` 等内核态同步调用辅助入口。

---

## 2. 调试与合并过程中解决的关键问题

### 2.1 LKL 启动联调期间的 3 个关键问题

1. **`evl_thread_factory` 初始化顺序**：`evl_thread_factory` 注册在 `evl_late_init_factories()` 中，若提前调用 `evl_lkl_init()` 会因 `evl_thread_factory` 未初始化导致 `evl_init_element()` 空指针解引用。将 `evl_lkl_init()` 移至 `evl_late_init_factories()` 之后、`evl_net_init()` 之前解决。
2. **SMP 定时器 ABBA 锁序死锁**：`evl_core_tick()` 持 `timer->base->lock` 回调 `evl_lkl_timer_handler()`（需拿 `lkl_timer_lock`），而早期 `timer_set_oneshot()` / `timer_free()` 持 `lkl_timer_lock` 调用 `evl_start_timer()` / `evl_stop_timer()`（需拿 `base->lock`）。将全部 `evl_*_timer()` 移出 `lkl_timer_lock` 后彻底消除死锁。
3. **GCC `-O2` 对 `evl_lkl_jmp_buf_set()` 的尾调用优化**：C 实现被 GCC 编译为 `pop %rbx; jmp *%rax`，在 `schedule()` 执行前即破坏栈帧导致 `longjmp()` 恢复损坏的 `%rbx`。将 `evl_lkl_jmp_buf_set()` 直接改为 `lkl_jmpbuf.S` 汇编实现后解决。

### 2.2 合并 `test_factory` 后的 6 处 Linux 6.12 `-Werror` 修复

合并 `test_factory`（提交 `3f17577e9`）无文本冲突，在 Linux 6.12 `-Werror` 编译下修复了以下 6 处问题（合并提交 `1a5eb1f35`）：

1. `include/evl/control.h`：补充 `#include <linux/dovetail.h>`（声明 `dovetail_mm_state()`）。
2. `include/evl/thread.h`：补充 `void evl_thread_publish(struct evl_thread *thread);` 原型。
3. `kernel/evl/factory_internal.h`：补充 `evl_net_publish_factory()` 与 `evl_host_flush_shells()` 声明。
4. `kernel/evl/factory_core.c`：将内部函数 `evl_export_publish_id()` 改为 `static`。
5. `kernel/evl/factory_core.c`：`evl_factory_snap_selftest()` 中局部变量 `struct evl_export_snap` 达 2320B（超出 2048B 栈帧上限），改为 `kzalloc`/`kfree`。
6. `kernel/evl/factory_linux.c` & `kernel/evl/factory_boot.c`：Linux 6.12 禁止调用 `flush_workqueue(system_wq)`（触发 `-Werror=attribute-warning`），改为创建私有工作队列 `evl_shell_wq = alloc_workqueue("evl_shell", WQ_UNBOUND, 1)` 并通过 `evl_host_flush_shells()` 排空。

### 2.3 代码审查后补齐的 4 项安全与边界修复

1. **失败回滚与 Parked 保护闭环（`init.c` / `lkl_host.c` / `lkl_pool.c`）**：
   - `evl_lkl_cleanup()` 改为返回 `int`，校验 halt `wait_for_completion_timeout()` 返回值，并在 R2 前核查 `evl_lkl_pool_active_count(&lkl_pool) == 0` 与 `lkl_timer_busy == 0`（避免对可能阻塞在重试 `-EINTR` 的 `evl_lkl_sem_down()` 内的 worker 调用 `evl_stop_kthread()`，也避免释放仍在使用的栈/堆/RAM）。
   - 启动超时、halt 超时或残留活跃线程时置 `lkl_parked = true` 返回错误；`init_core()` 检测到 `evl_lkl_is_parked()` 或 `evl_lkl_cleanup()` 非零返回后跳至 `out_parked`，同步跳过 factory / dovetail / 调度器 / OOB stage 拆除。
2. **`factory_lkl.c` owned 元素绑定条件修正**：将 `register_owned_element()` 中 `EVL_WARN_ON(CORE, test_bit(EVL_MM_INIT_BIT, &p->flags))` 改为 `!test_bit(...)`，修复 `__EVL_CLONE_OWNED` 元素未挂入 `oob_mm_state->elements` 导致退出不释放初始引用的缺陷。
3. **封锁门控覆盖建线程（`thread.h` / `thread.c` / `lkl_pool.c`）**：补齐 `evl_lkl_pool_is_sealed()` 读取检查与 `evl_kthread_seal_boot_alloc()`，在 `_evl_run_kthread()`、`__evl_run_kthread()` 和 `evl_lkl_pool_init()` 中于封锁后一律返回 `-EPERM`，并在自检阶段校验三重封锁均生效。
4. **自检默认关闭（`lkl_host.c`）**：`lkl_selftest_arg` 默认改为 `false`，避免正常启动期在活 LKL 内核上执行 32 槽池耗尽测试；回归验证时通过 `evl.lkl_selftest=1` 显式开启。

---

## 3. 编译产物审计与构建要点

### 3.1 构建要点

- `lkl-kabi`（`build/lkl-kabi`）：关闭 `PCI`、`NET`、`BLOCK`、`VIRTIO`、`VIRTIO_MMIO`、`VIRTIO_MENU`、`MMU`、`KASAN` 以及三项 `LKL_HOST_MEMCPY` / `LKL_HOST_MEMSET` / `LKL_HOST_MEMMOVE`，经 `objcopy` 段重命名后生成 `linux-evl/kernel/evl/lkl_blob.o_shipped`（约 100MB，通过 `linux-evl/.git/info/exclude` 忽略不入库）。
- `linux-evl-qemu`（`build/linux-evl-qemu`）：宿主机已安装 `elfutils-libelf-devel`（支持 `objtool` / `UNWINDER_ORC`）；无 `openssl-devel` 时关闭 `WIRELESS`/`CFG80211`/`KEXEC_SIG`/`SYSTEM_DATA_VERIFICATION`/`SYSTEM_TRUSTED_KEYRING`。

### 3.2 静态审计结果

- `lkl.o`：`nm -u` 仅剩 `lkl_bug`、`lkl_printf`；`GOTPCREL == 0`、`xmm == 0`。
- `kernel/evl/`：`-Werror` 零 C 警告、零 `objtool` 警告；`lkl_pool.o` 与 `lkl_host.o` 非启动路径无 `kmalloc`/`kzalloc`/`vmalloc`/`kthread_create_on_node` 调用。

---

## 4. QEMU + BusyBox 联合验证结果（`test_lkl_init` 合并 `test_factory` 后）

### 4.1 启动命令与环境说明

测试 initramfs：`/home/cxy/DEMO/busybox-1.36.1/rootfs.cpio.gz`（宿主机无 `/dev/kvm`，使用 QEMU TCG 时须传 `-cpu max` 支持 BusyBox SSE4.1 指令，并传 `nokaslr`）：

```bash
/home/cxy/qemu/bin/qemu-system-x86_64 \
  -cpu max -smp 2 -m 1G -no-reboot \
  -kernel /home/cxy/DEMO/xenoami/build/linux-evl-qemu/arch/x86/boot/bzImage \
  -initrd /home/cxy/DEMO/busybox-1.36.1/rootfs.cpio.gz \
  -append "console=ttyS0 nokaslr loglevel=7" \
  -display none -monitor none -serial stdio
```

### 4.2 内核启动与双模式验证日志（零 BUG / Oops / WARNING）

#### 模式 A：默认启动（`console=ttyS0 nokaslr loglevel=7`，不触发池耗尽自检）

```text
[    1.806407] EVL: factory self-check passed (abort put reclaim snap seal)
[    1.985286] EVL: LKL thread pool initialized (32 oob workers, prio=1, 64KB guarded stacks)
[    1.988126] EVL: boot memory allocation sealed
[    2.148147] [LKL] [    0.000000] Linux version 6.12.0+ ...
[    2.298698] EVL: LKL started under EVL (mem=32MB, pool=32 workers, active=14, peak=15)
[    2.299356] EVL: core started
[    3.248783] Run /init as init process
```

#### 模式 B：边界自检启动（追加 `evl.lkl_selftest=1`，覆盖三重封锁与 6 项边界自检）

```text
[    1.806496] EVL: allocated EVL memory region 'evl-sysheap' [ffa0000000183000..ffa0000000390000] (2100 KB data, 2 meta pages, private)
[    1.808263] EVL: registered memory region 'evl-shm' [ffa0000000391000..ffa0000000395000] (16 KB, shared)
[    1.811276] EVL: nested LKL not started; domain frontend is in-process, no host-device fallback
[    1.842252] EVL: factory self-check passed (abort put reclaim snap seal)
[    1.971830] EVL: allocated EVL memory region 'evl-lkl-ram' [ffa00000003b6000..ffa00000023b6000] (32768 KB data, 17 meta pages, private)
[    1.980898] EVL: allocated EVL memory region 'evl-lkl-heap' [ffa00000023b9000..ffa00000025c6000] (2100 KB data, 2 meta pages, private)
[    1.991574] EVL: allocated EVL guarded slots 'evl-lkl-stacks' (34 x 64 KB + 4KB guard/slot, 2 meta pages, private)
[    2.028972] EVL: LKL thread pool initialized (32 oob workers, prio=1, 64KB guarded stacks)
[    2.034601] EVL: boot memory allocation sealed
[    2.035027] EVL: LKL boot seal check passed (mem=-EPERM, pool=-EPERM, kthread=-EPERM)
[    2.163404] [LKL] [    0.000000] Linux version 6.12.0+ ...
[    2.163404] [LKL] [    0.000000] Kernel command line:  mem=32M loglevel=6
[    2.308013] EVL: LKL selftest: [1] internal selftest...
[    2.327774] EVL: LKL selftest: [1] done (53 ms)
[    2.327774] EVL: LKL selftest: [2] seal...
[    2.327774] EVL: LKL selftest: [3] timer clamp & free...
[    2.368320] EVL: LKL selftest: [4a] unjoined exit...
[    2.373028] EVL: LKL selftest: [4b] reuse & late join...
[    2.374247] EVL: LKL selftest: [4c] concurrent join...
[    2.375818] EVL: LKL selftest: [4d] pool exhaustion...
[    2.375818] EVL: LKL selftest: [5] syscall getpid...
[    2.375818] EVL: LKL selftest: [6] canaries...
[    2.375818] EVL: LKL selftest PASSED (ram/pfn/seal ok, msleep=53ms, clamp/timer_free ok, pool peak=32/32 created=77 exited=63 joined=62 exhausted=2, getpid=1, canaries ok)
[    2.390734] EVL: LKL started under EVL (mem=32MB, pool=32 workers, active=14, peak=32)
[    2.391446] EVL: core started
[    3.347002] Run /init as init process
```

### 4.3 BusyBox 运行时与 `factory` 隔离验证

| 验证项 | 命令 / 检查内容 | 实测结果 |
|---|---|---|
| `/dev/evl/*` 设备节点 | `ls /dev/evl /dev/evl/{clock,thread,xbuf,monitor}` | `control`、`poll`、`random`、`trace`、`clock/{monotonic,monotonic_raw,realtime}`、`{thread,monitor,xbuf,observable,proxy}/clone` 全部就绪 |
| `control` / `clock` 快照读取 | `cat /sys/devices/virtual/evl/control/{abi,cpus,state}` 及 `clock/{monotonic,realtime}/gravity` | `abi=47`、`cpus=0-1`、`state=running`、`gravity=0i 3000k 3000u` |
| 宿主写保护（`-EROFS`） | 写入 `control/state` 与 `clock/monotonic/gravity` | 均返回 `Read-only file system`（退出码 `1`），`control/state` 保持 `running` |
| 线程快照读取 | `cat /sys/devices/virtual/thread/evl-lkl-0/{state,sched,timeout,stats,observable}` | `state=0xa0`、`sched=0 1 1 fifo`、`timeout=0`、`stats=0 0 0 0 0 0`、`observable=0` |
| 敏感属性移除 | 检查 `thread/evl-lkl-0/{pid,wchan}` | 均不存在（已按 `factory` 拆分策略移除） |
| `clone` 节点隔离 | 检查 `thread/clone/state` 与 `monitor/clone/state` | 均不存在（`clone` 节点不携带实例属性） |
| 运行期 `dmesg` 检查 | 扫描 `BUG:/Oops:/WARNING:/Call Trace:/segfault` | 无任何异常（`DMESG_CLEAN`） |

> 后续衔接说明：当前 `factory_boot.c` 的 `evl_lkl_try_start()` 仍保留原 `test_factory` 的占位日志（`factory_lkl.c` 域内前端暂为进程内 `fd_install`），而真实 LKL 实例已在 `evl_lkl_init()` 阶段完整运行。下一步可将 `factory_lkl.c` 的域内字符设备与 fd 路由接入已启动的 LKL 实例。
