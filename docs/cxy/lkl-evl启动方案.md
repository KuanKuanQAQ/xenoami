# EVL 依赖 LKL 启动方案（纯 OOB 不返还模型）

> 对照仓库：`linux-evl`、`lkl`。本文档说明 EVL 在内核启动期承载并启动 LKL 的核心设计：EVL 独立内存空间注册机制、启动期预注册 EVL OOB 线程池（含带 4KB 保护页的 64KB 独立栈）、全量 42 项 `lkl_host_operations` 实现以及启动封锁与超时回滚闭环。具体代码落点与验证结果见 [lkl-evl代码改动与验证说明.md](lkl-evl代码改动与验证说明.md)。

## 1. 目标、范围与安全模型

### 1.1 目标与核心不变量

本阶段目标：使 Xenomai 4 EVL 在内核态可信域 $Z$ 中独立申请并登记自身与 LKL 所需内存、预建 EVL OOB 线程池并实现内核态 `lkl_host_operations`，在 `device_initcall(evl_init)` 阶段完成 LKL 启动与全边界条件自检，同时与 `factory` 本体/sysfs 拆分方案协同工作。

核心不变量：

1. **纯 OOB 不返还模型**：
   - LKL 全部工作线程、定时器线程与池外引导线程均常驻 EVL oob 阶段，启动后不再返回 Linux in-band，不引入 in-band → oob 跨阶段代理队列。
   - **OOB-Only 调用契约**：所有可能阻塞的 `host_ops`（`sem_down`、`mutex_lock`、`thread_join`）及 LKL 有状态入口（`lkl_start_kernel`、`lkl_syscall` 等）严格限定仅从 EVL oob 上下文调用（代码中以 `EVL_WARN_ON_ONCE(CORE, !running_oob())` 断言）。若未来需要 in-band 调用 LKL，须另建请求队列 + `completion` 转交路径。
2. **启动期可信窗口与“启动前封锁”**：
   - 仅在 `device_initcall(evl_init)` 启动期（无用户态进程）向 Linux 申请页对齐物理页及预建 `evl_kthread`。
   - **封锁时机**：内存区域、线程池、池外引导/定时器线程（及显式开启 `evl.lkl_selftest=1` 时的 2 条辅助线程）全部构建完成后、**调用 `lkl_start_kernel()` 之前**立刻封锁（`evl_lkl_pool_seal()` + `evl_kthread_seal_boot_alloc()` + `evl_mem_seal_boot_alloc()`）。封锁后任何对 `evl_mem_alloc_region()`、`evl_lkl_pool_init()`、`evl_run_kthread()` 的调用一律返回 `-EPERM`。
3. **实时性硬约束**：
   - 通用 LKL 线程池优先级为 `SCHED_FIFO prio = 1`；专用定时器线程 `evl-lkl-timer` 为 `prio = 2`（硬中断回调仅置 pending 并 `evl_up()`，绝不在硬中断中调用 `lkl_trigger_irq()`）。实时 EVL 应用（`prio >= 3`）可随时抢占 LKL。

### 1.2 总体启动时序

```mermaid
sequenceDiagram
    participant Boot as Linux kernel_init (启动期可信)
    participant EVL as EVL Core (init_core)
    participant Mem as 机制一: EVL 独立内存空间
    participant Fac as factory (core/boot/lkl/linux)
    participant Pool as 机制二: EVL OOB 线程池 + 64KB 保护栈
    participant BootThr as 池外引导线程 evl-lkl-boot (oob)
    participant LKL as LKL (lkl_blob.o)

    Boot->>EVL: device_initcall(evl_init) -> init_core()
    EVL->>Mem: 1. evl_init_memory(): 注册 EVL_MEM_SYSTEM_HEAP (内嵌 pagemap) & evl-shm
    EVL->>Fac: 2. evl_early_init_factories() -> clock / sched / tick / dovetail_start()
    EVL->>Fac: 3. evl_late_init_factories() (注册 thread 等工厂 + factory 自检与封存)

    Note over EVL,BootThr: === 启动期可信窗口 (允许 alloc_page / vmap / evl_run_kthread) ===
    EVL->>Mem: 4. 申请并注册 EVL_MEM_LKL_RAM (32MB)<br/>EVL_MEM_LKL_HOST_HEAP (2MB)<br/>EVL_MEM_THREAD_STACKS (34 × 64KB, 每槽独立 vmap 附 4KB 保护页)
    EVL->>Pool: 5. 预创建 32 个 evl-lkl-0..31 (prio=1) + 1 个 evl-lkl-timer (prio=2)<br/>+ 若开自检: 2 个普通 16KB 栈辅助线程 evl-lkl-test-0/1
    EVL->>BootThr: 6. 预创建池外独立 evl-lkl-boot (prio=1, 独占 64KB 栈)
    EVL->>Mem: 7. 立即封锁: evl_lkl_pool_seal() & evl_kthread_seal_boot_alloc() & evl_mem_seal_boot_alloc()
    Note over EVL,LKL: === 此后严禁任何 Linux 内存分配或 kthread_run ===

    EVL->>BootThr: 8. 唤醒 evl-lkl-boot，init_core 带超时等待 completion (30s)
    activate BootThr
    BootThr->>LKL: (切入 64KB 栈) lkl_init(&evl_lkl_host_ops)
    BootThr->>LKL: lkl_start_kernel("mem=32M loglevel=6")
    LKL->>Pool: thread_create() -> 池空即返 0，绝不阻塞
    LKL->>Mem: bootmem_init -> page_alloc(32MB) -> 返回 EVL_MEM_LKL_RAM
    LKL-->>BootThr: lkl_run_init() -> sem_up(init_sem) -> thread_exit() (归还槽位)
    Note over BootThr,LKL: host0 记录 evl-lkl-boot 的 tid；evl-lkl-boot 永不还回池子
    BootThr->>LKL: evl_lkl_selftest() (内存/封锁/定时器/线程池并发与耗尽/syscall/金丝雀)
    BootThr-->>EVL: evl_inband_notify_post(&lkl_boot_done_notify)
    Note over BootThr: 在 lkl_boot_cmd_sem 上永久休眠于 oob（仅回滚/停机时执行 lkl_sys_halt）
    deactivate BootThr

    EVL->>EVL: 9. 关闭启动期 print -> 回收自检辅助线程 -> evl_net_init() -> core started
```

> 说明：`evl_thread_factory` 位于 `late_factories[]`，因此在 `init_core()` 中 `evl_lkl_init()` 安排在 `evl_late_init_factories()` 之后、`evl_net_init()` 之前。`factory` 封存（`EVL_STAGE_SEALED`）仅拒绝用户态 `ioctl_clone_device()`，不影响内核态 `evl_run_kthread()` / `evl_create_core_device()`。

---

## 2. 关键并发与隔离设计要点

1. **非阻塞 `timer_free()` 与锁序解耦（消除 ABBA 与自死锁）**：
   - `lkl_sys_halt()` 中的 `tick_suspend_local()` 持有 LKL CPU；若 `timer_free()` 等待 `evl-lkl-timer`，对端在 `lkl_trigger_irq()` → `lkl_cpu_get()` 等同一把 CPU 会死锁。
   - 同时，`evl_core_tick()` 持 `timer->base->lock` 回调 `evl_lkl_timer_handler()`（需拿 `lkl_timer_lock`），因此 `timer_set_oneshot()` / `timer_free()` **绝不能**在持有 `lkl_timer_lock` 期间调用 `evl_start_timer()` / `evl_stop_timer()`。
   - **实现**：静态 4 槽表（`EVL_LKL_MAX_TIMERS = 4`，永不动态释放）+ `hard_spinlock_t lkl_timer_lock` + `dead` 标志。`timer_free()` 加锁置 `dead = true; fn = NULL; pending = false;` 后先解锁，再在锁外调用 `evl_stop_timer()` / `evl_destroy_timer()` 立即返回，绝不等待定时器线程。
2. **回滚与半截启动超时分离（禁止 `sem_down()` 跳走）**：
   - `sem_down()` 遇 `-EINTR` 始终重试，绝不 `longjmp` 跳走，防止漏减 `lkl_cpu_get()` 的 `cpu.shutdown_gate`。
   - `evl_lkl_init()` 与 `evl_lkl_cleanup()` 均使用 `wait_for_completion_timeout(&lkl_boot_done, msecs_to_jiffies(30000))`：
     - **干净失败回滚**：`lkl_init`/`lkl_start_kernel` 报错、自检失败、或后续 `evl_net_init()` 失败时，`evl_lkl_cleanup()` 先在 R1 让 `evl-lkl-boot` 执行 `lkl_sys_halt()` + `lkl_cleanup()`，并检查 halt 未超时且所有 pool worker（`active_cnt == 0`）与 `evl-lkl-timer`（`lkl_timer_busy == 0`）均已退回 16KB 栈后，才执行 R2–R4 停止线程与释放堆/内存区，返回 `0` 交由 `init_core()` 继续拆除 EVL 核心。
     - **Parked 保护（启动超时 / halt 超时 / 残留活跃线程）**：若启动超时、halt 超时、或 halt 后仍有 worker/timer 线程停留在 LKL 内部（如卡在忽略 `-EINTR` 的 `evl_lkl_sem_down()`），立即置 `lkl_parked = true` 并跳过 R2–R4（绝不调用 `evl_stop_kthread()` 或释放栈/堆/RAM）；`init_core()` 检查 `evl_lkl_is_parked()` 或 `evl_lkl_cleanup()` 非零返回后跳至 `out_parked`，同步跳过 factory / dovetail / 调度器 / OOB stage 拆除，避免活着的 LKL 线程触发 UAF。
3. **槽位归还与下一次唤醒重叠的读写序**：
   - `lkl_run_init()` 等未 join 任务退出归还 `free_list` 后，在 worker 再次进入 `evl_down(&w->work_sem)` 前，新的 `thread_create()` 可能已弹出 `w` 并 `evl_up(&w->work_sem)`。
   - **实现**：计数信号量 `w->work_sem` 吸收提前唤醒；worker 主循环**严格在 `evl_down(&w->work_sem)` 返回后**才一次性读取 `fn = READ_ONCE(w->fn); arg = READ_ONCE(w->arg);` 并清零，再切栈执行。归还 `free_list` 之后 worker 绝不再读写 `w->fn`/`w->arg`。
4. **34 块 64KB 栈之间硬件 4KB 未映射保护页**：
   - 每个 64KB 栈槽位（16 页）独立调用一次 `vmap(slot_pages, 16, VM_MAP, PAGE_KERNEL)`，依赖 Linux `vmalloc` 在每个 `vmap` 尾部默认附带的 `PAGE_SIZE` 未映射保护页，确保任意一块栈溢出立即 `#PF` 而不污染相邻栈；全部 544 个 `struct page *` 与 34 个虚拟基址仍汇总存于 `EVL_MEM_THREAD_STACKS` 头部元数据页中，供后续统一页保护遍历，并辅以栈底 64 位金丝雀校验。
5. **`evl_lkl_jmp_buf_set()` 纯汇编实现（免疫 `-O2` 尾调用优化）**：
   - C 包装函数在 GCC `-O2` 下会触发尾调用优化（`pop %rbx; jmp *%rax`），在 `f()` 执行前就破坏栈帧导致 `longjmp()` 恢复错误寄存器。将 `evl_lkl_jmp_buf_set()` 直接在 `lkl_jmpbuf.S` 中用 x86_64 汇编实现（保存现场后以 `subq $8, %rsp; call *%rsi; addq $8, %rsp; ret` 调用 `f()`）彻底规避该问题。
6. **自检默认关闭（按需开启）+ LKL `MEMCPY/MEMSET/MEMMOVE` 全关**：
   - 边界自检包含在活 LKL 内核上执行线程池耗尽测试（会将 32 个 worker 全部占满），因此 `evl.lkl_selftest` 默认关闭（`false`），避免正常启动期对真实 LKL 后台线程造成 `-ENOMEM` 冲击；需要回归验证时通过内核启动参数 `evl.lkl_selftest=1` 显式开启（此时在封锁前预建 2 条 16KB 栈辅助线程 `evl-lkl-test-0/1`，并额外校验内存/线程池/`evl_run_kthread()` 三重封锁返回 `-EPERM`）。
   - 构建 `lkl-kabi` 时同时关闭 `CONFIG_LKL_HOST_MEMCPY`、`CONFIG_LKL_HOST_MEMSET`、`CONFIG_LKL_HOST_MEMMOVE`（避免 LKL 内部字符串操作回调宿主），同时在 `lkl_host.c` 中保留本地可信 C 实现兜底。

---

## 3. 机制一：EVL 独立内存空间与统一注册接口

### 3.1 NOMMU / FLATMEM 高半区 `vmap` 地址可行性

`lkl` 的 `arch/lkl/include/asm/page.h` 在包含 `page-nommu.h` 前定义 `ARCH_PFN_OFFSET = memory_start >> PAGE_SHIFT`；`__pa`/`__va` 恒等，`memblock.current_limit = ~0ULL`；`__pfn_to_page(pfn) = mem_map + (pfn - ARCH_PFN_OFFSET)`，`pfn_to_virt(pfn) = (void *)(pfn << 12)`，因此高半区 `vmap` 地址的无符号 PFN 往返成立（并已纳入自检项 `[1]` 实机验证）。

### 3.2 区域登记表与接口

定义于 `linux-evl/include/evl/memory.h` 与 `linux-evl/kernel/evl/memory.c`：

- `evl_mem_regions[EVL_MAX_MEM_REGIONS]`（16 项）统一记录各区域标签（`EVL_MEM_SYSTEM_HEAP`、`EVL_MEM_SHARED_HEAP`、`EVL_MEM_LKL_RAM`、`EVL_MEM_LKL_HOST_HEAP`、`EVL_MEM_THREAD_STACKS`、`EVL_MEM_STATIC_IMAGE`）与标志（`PRIVATE` / `SHARED` / `VMAPPED` / `GUARDED_SLOTS` / `IN_USE`）。
- 所有区域的 `struct page **` 数组及多槽 `slot_vaddrs[]` 数组均内嵌于本区域头部元数据页中，**不依赖任何 Linux `kmalloc` 元数据**。
- 提供接口：
  - `evl_mem_alloc_region()`：单段连续页对齐 `alloc_page + vmap`；封锁后返回 `ERR_PTR(-EPERM)`。
  - `evl_mem_alloc_guarded_slots()`：多槽独立 `vmap` 分配（每槽自动附 4KB 保护页）。
  - `evl_mem_free_region()`：仅用于启动失败回滚。
  - `evl_mem_register_region()` / `evl_mem_for_each_region()`：通用登记与后续页表/PKS/EPT 隔离统一遍历接口。
  - `evl_mem_seal_boot_alloc()`：在 `lkl_start_kernel()` 前永久封锁启动期向 Linux 申请页的能力。
  - `evl_init_heap_in_region()`：从区域头部直接切分 `pagemap`，消除 `evl_init_heap()` 对 `kzalloc()` 的依赖。

### 3.3 EVL 独立内存空间布局

| 区域名 | Tag | 标志 | 默认大小 | 管理方式 |
|---|---|---|---|---|
| `evl-sysheap` | `EVL_MEM_SYSTEM_HEAP` | `PRIVATE \| VMAPPED` | `CONFIG_EVL_COREMEM_SIZE` (2 MB) | `evl_init_heap_in_region` |
| `evl-shm` | `EVL_MEM_SHARED_HEAP` | `SHARED` | 自动计算 (16 KB) | `evl_shared_heap` |
| `evl-lkl-ram` | `EVL_MEM_LKL_RAM` | `PRIVATE \| VMAPPED` | 32 MB (`evl.lkl_mem_mb`) | LKL 内部 `bootmem`/buddy/SLUB |
| `evl-lkl-heap` | `EVL_MEM_LKL_HOST_HEAP` | `PRIVATE \| VMAPPED` | 2 MB | `evl_init_heap_in_region` |
| `evl-lkl-stacks` | `EVL_MEM_THREAD_STACKS` | `PRIVATE \| GUARDED_SLOTS` | 34 × 64 KB + 4KB 保护页/槽 | 32 池 worker + 引导 + 定时器独立栈 + 金丝雀 |

---

## 4. 机制二：启动期预注册 EVL OOB 线程池与带保护页 64KB 栈

定义于 `linux-evl/include/evl/lkl_pool.h`、`linux-evl/kernel/evl/lkl_pool.c`、`linux-evl/kernel/evl/lkl_jmpbuf.S`。

### 4.1 线程角色划分

| 角色 | 数量 | 优先级 | 池归属 | 栈配置 | 生命周期 |
|---|---|---|---|---|---|
| 通用 LKL 线程池 (`evl-lkl-0..31`) | 32 | `FIFO prio = 1` | 池内 | 64KB 独立栈 + 4KB 保护页 | 服务 `thread_create()`；退出经 `exit_jb` 回原栈并归还空闲队列，永不返回 Linux |
| 池外启动引导线程 (`evl-lkl-boot`) | 1 | `FIFO prio = 1` | 池外 | 64KB 独立栈 + 4KB 保护页 | 执行 `lkl_init`/`lkl_start_kernel`/自检，持久化 `host0->tid`；完成后休眠于 `lkl_boot_cmd_sem` |
| 专用定时器线程 (`evl-lkl-timer`) | 1 | `FIFO prio = 2` | 池外 | 64KB 独立栈 + 4KB 保护页 | 等待 `lkl_timer_sem`，在 64KB 栈上执行 `fn()`（`lkl_trigger_irq`） |
| 自检辅助线程 (`evl-lkl-test-0/1`) | 2（可选） | `FIFO prio = 1` | 池外 | 普通 16KB 栈（不进 LKL） | 封锁前预建，仅用于并发 `thread_join` 自检，自检结束即停止 |

### 4.2 双 `jmp_buf` 与并发 `join` 协议

- **双 `jmp_buf` 分离**：`evl_lkl_call_on_stack()` 使用 `w->exit_jb` 完成 16KB kthread 栈与 64KB LKL 栈的切换与退出返回；LKL 调度器使用 `evl_lkl_jmp_buf_set()` / `evl_lkl_jmp_buf_longjmp()` 在 64KB 栈内部切换，两者互不干扰。
- **非阻塞创建**：`evl_lkl_pool_spawn()` 池空时递增 `exhausted_cnt` 并立刻返回 `0`（绝不阻塞）。
- **64 位带代次 TID**：`((u64)(idx & 0xFFFF) << 48) | ((gen & 0x7FFFFFFFFFFFULL) << 1) | 1ULL`（池外线程以 `(lkl_thread_t)evl_current()` 区分，bit0=0）。
- **并发/迟到/未 join 回收**：
  - 退出时 `evl_lkl_worker_finish(w)` 持 `pool->lock` 执行 `smp_store_release(&w->done_gen, w->gen)`；若 `join_waiters > 0` 则置 `SLOT_JOINING` 并 `evl_flush_wait(&w->join_wq, 0)` 唤醒所有并发 joiner，待最后一个 joiner 退出再挂回 `free_list`；否则直接转 `SLOT_FREE` 归还 `free_list`（保证 `lkl_run_init()` 零泄漏）。
  - `evl_lkl_pool_join(tid)` 通过永不清零的单调 `done_gen`（`smp_load_acquire`）判断目标代次是否已完成，迟到 join 或槽位复用后 join 均立即返回 `0`。

---

## 5. 机制三：`struct lkl_host_operations` 全量 42 字段对照

对照 `lkl/arch/lkl/include/uapi/asm/host_ops.h` 全部 42 个字段（22 必须 + 10 推荐/兜底 + 10 置 `NULL`）：

| 字段 | 分类 | 实现要点 |
|---|---|---|
| `virtio_devices` | 置 `NULL` | 已关闭 `VIRTIO` / `VIRTIO_MMIO` |
| `print` | 启动期启用 | 启动期走 Dovetail oob-safe `vprintk`；启动完成后关闭（可通过 `evl.lkl_runtime_print=1` 打开） |
| `panic` | 必须 | `panic("EVL/LKL panic")` |
| `sem_alloc/free/up/down` (4) | 必须 | `evl_lkl_heap` + `evl_ksem`；`sem_down` 断言 `running_oob()`，`-EINTR` 重试绝不 `longjmp` |
| `mutex_alloc/free/lock/unlock` (4) | 必须 | `evl_lkl_heap` + `evl_kmutex`（PI）+ 可选递归计数；`mutex_lock` 断言 `running_oob()` |
| `thread_create/exit/join/self/equal` (5) | 必须 | 对接 `lkl_pool`；`thread_detach` / `thread_stack` 置 `NULL` |
| `tls_alloc/free/set/get` (4) | 推荐 | 静态 8-key 表 + `evl_thread->lkl_tls[8]`，纯 OOB O(1) 访问 |
| `mem_alloc/free` (2) | 兜底 | `evl_alloc_chunk` / `evl_free_chunk(&evl_lkl_heap, ...)` |
| `page_alloc/free` (2) | 必须 | 直接交付/归还预注册的 `EVL_MEM_LKL_RAM`（32MB） |
| `time` | 必须 | `(unsigned long long)evl_ktime_monotonic()` |
| `timer_alloc/set_oneshot/free` (3) | 必须 | 静态 4 槽 + `hard_spinlock_t` + `dead` 标志；`delta` 钳位至 `[1, (KTIME_MAX - now) >> 1]`；`evl_*_timer()` 全部在锁外调用，`timer_free` 非阻塞返回 |
| `jmp_buf_set/longjmp` (2) | 必须 | x86_64 汇编 `lkl_jmpbuf.S`（`OBJECT_FILES_NON_STANDARD`） |
| `memcpy/memset/memmove` (3) | 关闭 Kconfig + 本地兜底 | `lkl-kabi` 全关三项 Kconfig，并在 `lkl_host.c` 保留本地可信 C 实现兜底 |
| `ioremap/iomem_access/mmap/munmap/shmem_init/shmem_mmap/pci_ops` (7) | 置 `NULL` | 已关闭 `PCI`/`MMU`/`KASAN` |
