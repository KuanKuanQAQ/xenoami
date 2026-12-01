# `test_lkl_init` 分支启动流程与 Factory 架构设计总结

> **文档定位**：本文面向架构评审、跨团队协作与第三方技术交流，系统阐述 `test_lkl_init` 分支（覆盖 `linux-evl`、`lkl`、`libevl` 三个仓库）在**内核启动流程**与 **`factory` 对象/设备治理体系**两方面的整体架构演进、核心设计思路与安全边界保障。
>
> **关联专项文档**（供深入查阅代码级细节）：
> - 启动与运行时：[lkl-evl启动方案.md](lkl-evl启动方案.md) · [lkl-evl代码改动与验证说明.md](lkl-evl代码改动与验证说明.md)
> - Factory 拆分：[factory拆分方案.md](factory拆分方案.md) · [factory代码改动说明.md](factory代码改动说明.md) · [factory外围模块改动说明.md](factory外围模块改动说明.md)

---

## 1. 背景与核心目标：从“调度隔离”走向“可信域隔离”

### 1.1 原有架构的耦合瓶颈

在标准的 Xenomai 4（EVL）双内核架构中，实时核心借助 Dovetail 管线获得了独立于普通 Linux 的带外（Out-of-Band, OOB）中断与调度阶段，从而保障了微秒级实时确定性。然而，从安全隔离与信任边界的视角审视，原有架构仍然存在深层次的宿主耦合：

1. **资源与执行环境耦合**：EVL 的运行时内存散落在普通 Linux 的通用分配器中，缺乏清晰的物理页边界；内部依赖的基础内核设施也直接复用宿主 Linux 的动态分配与内核线程机制，难以在后续引入硬件级内存保护（如 PKS、EPT 或独立页表）。
2. **对象模型与设备外壳耦合**：原单体 `kernel/evl/factory.c`（约 969 行）将 EVL 内部对象账本、Linux 字符设备（`cdev`/`device`）、`/dev/evl` 文件描述符绑定以及 `/sys` 属性回调混杂在同一结构体与同一生命周期内。普通 Linux 侧读取一个 sysfs 文件就会直接解引用 EVL 内部对象指针、增加引用计数甚至抢占实时锁；写入某些 sysfs 节点甚至能够直接启停实时核或篡改时钟与调度配额。
3. **文件描述符与生命周期耦合**：EVL 的 `/dev/evl/*` 设备节点和进程打开的文件描述符完全寄生在宿主 Linux 的 `devtmpfs` 与 `files_struct` 之上，且对象的最终回收往往受制于宿主侧设备注销或文件释放进度。

### 1.2 核心架构愿景与两项工程主线

针对上述问题，`test_lkl_init` 分支以**“将普通 Linux 视为不可信宿主，将 EVL 实时核与嵌入式 LKL（Linux Kernel Library）联合构建为独立内核可信域（Trust Domain Z）”**为顶层指导思想，同步推进并合流了两条核心架构主线：

- **主线一：可信启动与运行时基座（EVL 独立承载 LKL 启动）**  
  在系统启动期（用户态尚未介入的可信窗口内），由 EVL 一次性向宿主申请并登记全部专用物理内存与 OOB 线程池，并在启动嵌入式 LKL **之前**永久封锁动态向宿主申请内存与线程的通道；LKL 启动后完全运行在 EVL 自己的内存空间与纯 OOB 线程之上，不再依赖宿主 Linux 的调度与内存服务。
- **主线二：权威对象、VFS 与文件描述符治理（Factory 五分重构 + LKL VFS + 宿主只读镜像）**  
  将原单体 `factory` 按信任边界彻底拆解：EVL 对象账本留在可信域核心；权威的 `/dev/evl` 字符设备层次与每进程打开文件表整体迁入嵌入式 LKL 的 VFS 实例，通过带标签的域内 fd（`EVL_LKL_FD_TAG`）与 O(1) 私有查找表为可信应用服务；普通宿主进程看到的 `/dev/evl` 与 `/sys` 则全面降权为只读镜像文件系统（`evl_rofs`）与无锁静态文本快照，彻底斩断不可信宿主触达或篡改可信对象的路径。

---

## 2. 整体系统架构与信任边界全景

### 2.1 系统分层与双路径视图

重构完成后，整个系统的运行路径清晰地划分为**可信域路径**与**不可信宿主只读视图**两条互不混淆的通道：

```mermaid
flowchart TB
    subgraph User["用户态空间"]
        direction LR
        UTrust["可信实时应用 (libevl)<br/>lkl_open / lkl_ioctl / lkl_close / oob_*"]
        UHost["普通宿主进程 (shell / 监控工具)<br/>open(/dev/evl/...) / cat /sys/..."]
    end

    subgraph Boundary["系统调用与 VFS 隔离边界"]
        direction LR
        Prctl["EVL 专属系统调用门<br/>prctl(PR_OOB_SYSCALL)<br/>8 个 sys_evl_lkl_* + oob_*"]
        HostVFS["宿主 Linux VFS / sysfs<br/>devtmpfs S_AUTOMOUNT"]
    end

    subgraph HostView["宿主侧只读降权视图（不可信侧）"]
        direction TB
        ROFS["factory_rofs.c (evl_rofs)<br/>SB_RDONLY 只读 /dev/evl 镜像<br/>拒绝写/clone/mmap，仅放行公开读与 GET_* 白名单"]
        Sysfs["factory_linux.c<br/>无 cdev (devt=0) 的 sysfs 外壳<br/>seqlock 无锁读取静态快照 + evl_shell_wq 异步拆壳"]
    end

    subgraph TrustZ["内核可信域 Z（EVL + 嵌入式 LKL）"]
        direction TB
        subgraph FactoryZ["Factory 可信核心与域内前端"]
            FacCore["factory_core.c<br/>对象槽表 / 导出快照表 / 绑定表<br/>evl_reclaim 独立异步回收"]
            FacBoot["factory_boot.c<br/>PREPARING -> SEALED -> STOPPING<br/>启动编排与 8 项自检"]
            FacLKL["factory_lkl.c<br/>域内 fd 前端 + evl_domain_file<br/>oob_mm->lkl_pfiles O(1) OOB 查找表"]
        end

        subgraph LKLRuntime["嵌入式 LKL 运行时与权威 VFS"]
            Host0["evl_lkl_exec_in_host0() RPC 门控<br/>(evl-lkl-boot 64KB OOB 栈)"]
            LKLVFS["lkl/arch/lkl/kernel/evl_vfs.c<br/>权威 /dev/evl 节点树 + 每进程 files_struct<br/>12 个 lkl_evl_* 标量句柄入口"]
            LKLHost["lkl_host.c (42 项纯 OOB host_ops)<br/>32 Worker OOB 线程池 + 专用 Timer 线程"]
        end

        Mem["EVL 独立内存登记表 (memory.c)<br/>evl-sysheap / evl-lkl-ram (32MB) / evl-lkl-heap (4MB)<br/>34×64KB 独立保护页栈 / evl-shm (SHARED)"]
    end

    UTrust --> Prctl
    UHost --> HostVFS

    Prctl -->|慢路径 open/close/dup/fcntl| FacLKL
    Prctl -->|OOB 快路径 oob_read/write/ioctl| FacLKL
    FacLKL -->|O(1) 查 oob_mm->lkl_pfiles| FacCore
    FacLKL -->|经 host0 RPC 串行调用| Host0
    Host0 --> LKLVFS
    LKLVFS --> LKLHost
    LKLHost --> Mem
    FacCore --> Mem
    FacBoot --> FacCore
    FacBoot --> FacLKL
    FacBoot --> Sysfs

    HostVFS --> ROFS
    HostVFS --> Sysfs
    FacLKL -.->|同步公开节点目录| ROFS
    FacCore -.->|奇偶序号发布静态文本| Sysfs
    ROFS -.->|仅限导出表受控只读访问| FacCore
```

### 2.2 贯穿全局的五大设计不变量

向第三方阐述该架构时，可以将其凝练为五条清晰可验证的系统不变量：

1. **启动期一次性圈地、启动前落锁**：所有供 EVL 和 LKL 使用的物理页及内核承载线程必须在 `device_initcall(evl_init)` 阶段一次性申请与登记完毕，并在进入 `lkl_start_kernel()` **之前**执行三重封锁（内存、线程池、内核线程创建）。封锁之后，任何动态向宿主申请页或建线程的企图均直接返回 `-EPERM`，以代码机制强制证明可信域运行期的自给自足。
2. **纯 OOB 不返还与实时优先**：承载 LKL 的全部工作线程、引导线程和定时器线程一旦进入 EVL OOB 阶段即永久常驻，绝不回切 Linux in-band。同时将 LKL 通用线程池设为最低实时优先级（`SCHED_FIFO prio=1`）、定时器线程设为 `prio=2`，确保业务侧高优先级实时应用（`prio >= 3`）随时可以零延迟抢占 LKL。
3. **账本与外壳彻底解耦、宿主零持活指针**：EVL 对象本体不再嵌入任何宿主 `device`/`cdev`/`rcu` 结构；宿主侧 sysfs 外壳与只读文件上下文仅保存数值型导出编号与单调代次（`export_id + gen`），读取属性仅拷贝预先发布的静态文本快照，全程零锁、零 pin、零副作用。
4. **双域 `/dev/evl` 严格隔离、零宿主 fd 依赖**：可信域的所有打开、克隆、控制与 OOB 通信全部运行在 LKL 内部 VFS 与每进程专属 `files_struct` 上，对外颁布带高位标记（`EVL_LKL_FD_TAG = 1<<29`）的域内 fd；普通宿主访问 `/dev/evl` 看到的则是自动挂载的只读镜像 `evl_rofs`。普通宿主 fd 传入可信接口一律被 `-EBADF` 拒之门外，宿主侧任何写操作或克隆请求一律返回 `-EROFS`。
5. **故障安全与生命周期解耦**：一方面，启动或停机阶段一旦出现超时或有 OOB 线程滞留，系统选择将 LKL 与 EVL 核心原地“停放（Parked）”并对外标记为禁用，绝不在活线程脚下强行释放内存或拆除调度器；另一方面，可信对象的销毁与内存回收由可信侧独立完成，绝不阻塞等待不可信宿主完成 sysfs 设备注销。

---

## 3. 启动流程与 LKL 运行时基座的设计分析

启动流程的本质挑战是：**如何在不引入宿主运行时依赖、不破坏 EVL 实时性、且可安全处理任意异常回滚的前提下，把一整套嵌入式 Linux 内核（LKL）完整装入 EVL 实时核中运行？** 这一问题通过四层递进机制得以解决。

### 3.1 独立内存空间：整页登记、元数据自托管与硬件保护栈

为了给未来的硬件级页保护（PKS/EPT/独立页表）提供完整、无遗漏的物理页清单，EVL 引入了统一的内存区域登记表 `evl_mem_regions[16]`，对可信域内存实施“按域划分、整页登记、属性显式标注”的管理方式：

| 区域名称 | 区域标签 | 隔离属性 | 默认容量 | 核心用途与管理方式 |
|---|---|---|---|---|
| `evl-sysheap` | `EVL_MEM_SYSTEM_HEAP` | `PRIVATE \| VMAPPED` | 2 MB (`CONFIG_EVL_COREMEM_SIZE`) | EVL 核心系统堆（头部内嵌 `pagemap`） |
| `evl-shm` | `EVL_MEM_SHARED_HEAP` | `SHARED` | 自动计算（16 KB 起） | 显式跨域共享内存（映射至用户态共享区） |
| `evl-lkl-ram` | `EVL_MEM_LKL_RAM` | `PRIVATE \| VMAPPED` | 32 MB (`evl.lkl_mem_mb`) | 嵌入式 LKL 主内存（供 LKL 内部 bootmem/buddy/SLUB 及 LKL VFS 使用） |
| `evl-lkl-heap` | `EVL_MEM_LKL_HOST_HEAP` | `PRIVATE \| VMAPPED` | 4 MB (`CONFIG_EVL_LKL_HOST_HEAP_KB`) | LKL `host_ops` 同步原语、线程池描述符及可信域文件绑定/镜像表专用堆 |
| `evl-lkl-stacks` | `EVL_MEM_THREAD_STACKS` | `PRIVATE \| GUARDED_SLOTS` | 34 × 64 KB（每槽附 4 KB 保护页） | 32 个 LKL worker + 1 个引导线程 + 1 个定时器线程的独立运行栈 |

这一层中有三个极具针对性的工程设计：

1. **元数据完全自托管（零 Linux slab 残留）**：管理内存区域所需的 `struct page **` 数组、多槽虚拟地址表以及 EVL 堆自身的 `pagemap` 位图，不再调用 Linux 的 `kzalloc()` 分配，而是直接从该内存区域头部划出元数据页自持，避免了“数据页在可信域、管理元数据却散落在宿主 slab 中”的安全缝隙。
2. **每栈独立 `vmap` + 双重溢出防线**：LKL 的 VFS/内核调用链较深，加之 EVL 硬件时钟中断会直接压在当前 OOB 线程栈上，常规 16 KB 内核栈极易溢出。因此为每个 LKL 线程配备 64 KB 栈，并且**绝不将 34 块栈拼成一整块连续 `vmap`**，而是为每个槽位单独执行 `vmap()`——利用 Linux `vmalloc` 在每段独立映射末尾自动留出 4 KB 未映射保护页的特性，使任意线程的栈溢出瞬间触发硬件缺页异常（`#PF`），杜绝静默写穿相邻线程栈；同时在栈底写入 64 位金丝雀魔数（`EVL_LKL_STACK_CANARY`），在任务返回和自检阶段进行二次核验。
3. **高半区 `vmap` 地址的 NOMMU 往返验证**：LKL 采用 NOMMU/FLATMEM 模型，通过 `ARCH_PFN_OFFSET = memory_start >> PAGE_SHIFT` 实现恒等映射；系统将 `EVL_MEM_LKL_RAM` 的高半区 `vmap` 地址交由 LKL 接管，并在启动自检中严格验证多阶 `alloc_pages` 与 `virt_to_page`/`page_to_virt` 的无符号往返正确性。

### 3.2 纯 OOB 预建线程池与双栈切换机制

LKL 在启动与运行期间会通过 `thread_create()` / `thread_exit()` 动态起停内核线程（如 `kworker`、`lkl_run_init`）。如果每次都回退宿主调用 `kthread_run()`，既打破“封锁后不求宿主”的铁律，又会引入不可控的实时抖动。为此，系统设计了**启动期预建、运行期复用、永久常驻 OOB** 的线程管理模型：

- **三类专职线程分离**：
  - **通用线程池（`evl-lkl-0..31`，`FIFO prio=1`）**：响应 LKL 的 `thread_create()`，空闲时在各自信号量 `work_sem` 上睡眠，接到任务后切入专属 64 KB 栈执行，退出后自动归还空闲链表，永不退回 Linux in-band。
  - **池外引导与 RPC 线程（`evl-lkl-boot`，`FIFO prio=1`）**：不纳入通用池，专门承载 `lkl_init()`、`lkl_start_kernel()`、`lkl_evl_vfs_init()` 以及运行期的 LKL VFS RPC 与停机 `lkl_sys_halt()`。LKL 将其线程 ID 记录为 `host0`，独立放池外确保 `host0` 永不被复用或耗尽池容量。
  - **池外专用定时器线程（`evl-lkl-timer`，`FIFO prio=2`）**：优先级高于普通 LKL worker，用于承接 EVL 硬时钟中断投递的定时器到期信号并在 64 KB 栈上调用 `lkl_trigger_irq()`。硬中断回调本身只设置 `pending` 并唤醒信号量，绝不在硬中断上下文直接重入 LKL，兼顾了实时性与无重入死锁。
- **四个关键并发隐患的根治思路**：
  1. **池空绝不阻塞等待**：LKL 在持有自身全局 CPU 锁的情况下调用 `thread_create()`；若池空时睡眠等待其他线程退出，而退出的线程又需要获取同一把 LKL CPU 锁，必将发生死锁。因此池空时立刻递增统计并返回 `0`，由 LKL 干净地向上转化为 `-ENOMEM`。
  2. **双 `jmp_buf` 分层 + 手写汇编防尾调用破坏**：每个 worker 原本仅拥有 16 KB kthread 栈。系统用 `w->exit_jb` 专门管理“16 KB 栈 ↔ 64 KB 栈”的进出（无论 LKL 在多深的调用栈内调用 `thread_exit()`，都能一次长跳回到 16 KB 栈完成善后），而 LKL 内部协作调度器使用的 `sched_jb` 仅在 64 KB 栈内部切换，两套上下文完全正交。此外，由于 GCC 在 `-O2` 下会对 C 封装的 `jmp_buf_set` 执行尾调用优化、提前拆毁栈帧导致 `longjmp` 崩溃，该原语直接以纯 x86_64 汇编实现（`lkl_jmpbuf.S`），彻底免疫编译器优化副作用。
  3. **带代次 TID 与并发 `join` 协议**：池内线程的 64 位 TID 编码了槽位索引与单调递增代次 `gen`（并以最低位 `bit0=1` 与池外线程区分）。线程退出时以 release 语义发布永不清零的 `done_gen`：若存在等待中的 joiner，则将槽位转入 `SLOT_JOINING` 并广播唤醒所有并发 joiner，直到最后一位 joiner 离开才归还 `free_list`；若无人 join（如一次性初始化线程 `lkl_run_init`），则当场归还槽位，避免任何槽位泄漏，同时迟到 join 也能通过比对 `done_gen` 立即安全返回。
  4. **槽位提前复用竞态防护**：槽位刚放回 `free_list`，下一次 `thread_create()` 可能在原 worker 回到 `evl_down(&w->work_sem)` 前就已经写入新的 `fn/arg` 并 `evl_up()`。系统依靠计数信号量吸收提前唤醒，并严格约定 **worker 只有在 `evl_down()` 返回之后才一次性读取并清零 `fn/arg`**，归还空闲队列后绝不再触碰这两个字段。

### 3.3 全量 42 项 `lkl_host_operations` 与 `host0` 运行时 RPC 门控

系统完整对照 LKL 架构头文件，对全部 42 项 `lkl_host_operations` 进行了逐项收口（禁用 `PCI`/`MMU`/`VIRTIO`/`KASAN` 后将对应 10 项显式置 `NULL`，禁用 `CONFIG_LKL_HOST_MEMCPY/MEMSET/MEMMOVE` 防止 LKL 基础内存操作越界回调宿主，其余核心原语全部用 EVL 纯 OOB 原语实现）：

- **同步与内存原语**：信号量、带优先级继承（PI）的可选递归互斥锁均从 `evl_lkl_heap` 分配，底层对接 `evl_ksem` / `evl_kmutex`；所有阻塞路径断言 `running_oob()`，确保绝不从宿主 in-band 直接进入 LKL 阻塞态。`page_alloc/free` 直接交付预登记的 `EVL_MEM_LKL_RAM`。
- **定时器锁序解耦与非阻塞释放**：由于 EVL 时钟中断 `evl_core_tick()` 会先持 `timer->base->lock` 再进入回调拿 `lkl_timer_lock`，因此 `timer_set_oneshot()` 与 `timer_free()` 严格遵守“**锁内只改状态、锁外再调 `evl_start_timer()` / `evl_stop_timer()`**”的规则，彻底消除 SMP 上的 ABBA 死锁。同时定时器采用静态 4 槽表，`timer_free()` 置 `dead` 并停表即返回，绝不等待 `evl-lkl-timer`，避免停机时 `lkl_sys_halt()` 持 LKL CPU 锁与定时器线程互相死等。
- **运行时 `host0` RPC 门控（`evl_lkl_exec_in_host0` / `evl_lkl_exec_in_host0_collect`）**：由于 LKL 内部 VFS 严格遵循 OOB-only 契约，而可信应用的 `lkl_open`/`lkl_close`/`lkl_dup`/`lkl_fcntl` 等慢路径管理操作入口处于进程上下文，系统在 `evl-lkl-boot` 上扩展了 `EVL_LKL_BOOT_CMD_EXEC` 命令通道。所有对 LKL VFS 的调用都由 `lkl_exec_mutex` 串行保护，通过信号量唤醒常驻 OOB 的 `evl-lkl-boot`，在其 64 KB 独立栈上执行完毕后再经 `evl_inband_notify` 通知调用方完成。更关键的是，`evl_lkl_exec_in_host0_collect()` 允许调用方在释放 `lkl_exec_mutex` **之前**同步收走本次操作触发的 LKL 文件释放队列，确保释放归属严格隔离、不发生跨进程串扰。

### 3.4 协同启动时序与“原地停放（Parked）”容错闭环

将 LKL 启动与 `factory` 重构合流时，存在一个天然的**双向启动依赖**：
- `evl_lkl_init()` 需要预建 34 条 EVL 内核线程，这要求 `evl_thread_factory` 必须已经初始化；
- 而所有预建工厂的 `/dev/evl` 设备节点与核心公开元素（如时钟设备），又必须在 LKL 及其内部 `/dev/evl` VFS 就绪之后才能物化落盘。

为此，`init_core()` 采用**“先登记账本、再封锁启 LKL、最后物化节点并封存工厂”**的三段式启动编排，优雅解开了双向依赖：

```mermaid
flowchart TD
    S0["1. enable_oob_stage('EVL') + evl_init_memory()<br/>登记 evl-sysheap (PRIVATE) 与 evl-shm (SHARED)"]
    S1["2. evl_early_init_factories()<br/>启动 evl_reclaim 回收线程、注册 evl_rofs 自动挂载点、<br/>建立宿主 sysfs class、初始化 clock 工厂"]
    S2["3. 核心实时设施就绪<br/>evl_clock_init -> evl_init_sched -> evl_enable_tick -> dovetail_start()"]
    S3["4. evl_late_init_factories()<br/>初始化 control/thread/monitor/poll/xbuf/proxy/observable/rng/net/trace 工厂账本与初始快照<br/>（保持 EVL_STAGE_PREPARING，使 LKL 线程池可顺利挂载 thread 工厂）"]
    S4["5. evl_lkl_init() — 可信资源圈地与三重封锁<br/>① 申请 lkl-ram(32MB) / lkl-heap(4MB) / 34×64KB 保护页栈<br/>② 预建 32 worker + timer + boot（常驻 OOB）<br/>③ 立即执行三重封锁：pool_seal + kthread_seal + mem_seal<br/>④ 唤醒 evl-lkl-boot 在 64KB 栈执行 lkl_init + lkl_start_kernel + lkl_evl_vfs_init<br/>⑤ 若传参 evl.lkl_selftest=1，执行 6 项 LKL 边界自检"]
    S5["6. evl_factory_complete_lkl_boot()<br/>① 将全部早期/晚期工厂及既有公开元素补建到 LKL /dev/evl 与宿主 evl_rofs<br/>② 执行 8 项 factory + LKL VFS 端到端自检<br/>③ 置位 EVL_STAGE_SEALED（禁止动态新增工厂）"]
    S6["7. evl_net_init() -> evl_init_rng() -> EVL: core started"]

    S0 --> S1 --> S2 --> S3 --> S4 --> S5 --> S6

    S4 -.->|"启动超时 (30s) 或<br/>回滚时仍有活线程"| Parked["out_parked 原地停放保护<br/>置 lkl_parked=true，保留内存与 EVL 核心不拆<br/>外层 evl_init() 将对外状态标为 DISABLED 拒收请求<br/>彻底杜绝活线程 UAF 崩机"]
    S5 -.->|"失败回滚：evl_lkl_cleanup() 返回超时/忙碌"| Parked
```

**为什么必须引入“原地停放（Parked）”保护机制？**  
在 LKL 内部，`lkl_cpu_get()` 在持有 `cpu.shutdown_gate` 期间会进入 `sem_down()`。为了防止信号中断漏减引用计数导致停机永久自旋，`evl_lkl_sem_down()` 必须对 `-EINTR` 进行重试而绝不能强行长跳退出。这一正确性要求带来了一个必然推论：如果某条 LKL 线程在异常情况下卡在 `sem_down()` 中，强行对其调用 `evl_stop_kthread()` 会导致停机卡死，强行释放栈或拆除 EVL 调度器则会引发灾难性的内核 UAF 崩溃。

因此，`evl_lkl_cleanup()` 在执行停线程与释放内存之前设置了严格闸门：必须确认 `lkl_sys_halt()` 在 30 秒超时内完成、且通用池活跃计数 `active_cnt == 0`、定时器线程 `lkl_timer_busy == 0` 全部安全退回 16 KB 栈后，才允许走干净回滚路径；否则立即标记 `lkl_parked = true`，`init_core()` 同步跳至 `out_parked` 保留底层设施原地不动，同时外层 `evl_init()` 仍会将 EVL 对外状态置为 `EVL_STATE_DISABLED` 拒绝一切后续服务请求——以“宁可安全停放、绝不拆活线程地板”的原则守住内核稳定性底线。

---

## 4. Factory 体系重构与双域隔离的设计分析

如果说 LKL 启动流程建好了可信域的“地基与内核引擎”，那么 `factory` 重构就是围绕这套引擎建起了**权威对象账本、域内独立文件通道以及面向不可信宿主的单向只读防火墙**。

### 4.1 按信任边界“五分天下”的模块架构

原有的 `kernel/evl/factory.c` 已被彻底移除，取而代之的是职责高度正交的五个内核模块（`linux-evl`）与一个嵌入式 VFS 驱动（`lkl`）：

| 模块文件 | 所属域与角色定位 | 核心职责与设计边界 |
|---|---|---|
| `factory_core.c` | **可信域 Z · 核心账房** | 维护对象槽表（`slot/gen`）、导出快照表（256 槽）、文件绑定表（4096 槽）；负责名字查重、`PREP -> LIVE -> RETIRED` 状态机、奇偶序号快照发布与独立异步回收线程 `evl_reclaim`。 |
| `factory_boot.c` | **可信域 Z · 启动与状态机总管** | 管理 `PREPARING -> SEALED -> STOPPING` 生命周期；编排早期/晚期工厂创建、LKL 启动后的全量节点物化补建（`evl_factory_complete_lkl_boot`），并承载 8 项综合自检。 |
| `factory_lkl.c` | **可信域 Z · 权威 VFS 与 fd 前端** | 对接 LKL VFS（经 `host0` RPC 门控）；管理域内节点描述符表、`evl_domain_file`、每进程私有 fd 镜像表（`oob_mm->lkl_pfiles`）、8 个 `sys_evl_lkl_*` 系统调用、匿名内部 fd 安装与进程退出清理。 |
| `lkl/.../evl_vfs.c` | **可信域 Z · LKL 内部 `/dev/evl` 引擎** | 在 `EVL_MEM_LKL_RAM` 内构建权威 `/dev/evl` 字符设备目录树（最多 1024 个 minor）与每进程独立的 `struct files_struct`；对外仅暴露 12 个标量句柄/cookie 入口 `lkl_evl_*`。 |
| `factory_linux.c` | **宿主侧 · 纯 sysfs 只读外壳** | 仅负责 Linux `class`/`device` 与 sysfs 目录承载（显式置 `devt = 0`，不再创建任何宿主 `cdev`）；通过 `evl_host_show()` 无锁拷贝文本快照，并在私有工作队列 `evl_shell_wq` 上异步销毁退役外壳。 |
| `factory_rofs.c` | **宿主侧 · `/dev/evl` 只读镜像文件系统** | 注册 `evl_rofs`（`SB_RDONLY \| SB_NOEXEC \| SB_NOSUID`），借助 `devtmpfs` `S_AUTOMOUNT` 自动挂载至宿主 `/dev/evl`；镜像 LKL 公开节点，拦截一切写/创建/克隆操作，仅放行公开只读流与显式白名单查询。 |

### 4.2 可信账本重构：去宿主化对象模型与独立异步回收

1. **彻底瘦身的 `evl_element` 与间接编号绑定**：  
   公共结构 `struct evl_element` 删去了 `cdev`、`dev`、`devname`、`hash`、`fpriv`、`rcu`、`flush`、`put_call` 等所有宿主设备与 RCU 字段，仅保留对象身份（`slot`/`gen`、`name[]`、引用计数 `ns_node`、`export_id`、`state`、防重入 `disposed` 标志等）。同时：
   - 文件侧 `struct evl_file_binding` 不再存放 `struct evl_element *` 裸指针，而只保存数值型的 `bind_id + bind_gen`；`element_of(filp)` 通过查 `bindings[]` 并校验代次还原对象，防止悬垂指针与槽位复用导致的 ABA 误命中。
   - 宿主侧彻底移除了 `evl_get_element_by_dev()`，sysfs 回调无法再经 `dev->driver_data` 触碰真实 EVL 对象。
2. **可信回收绝不等待不可信宿主**：  
   当对象的最后一个引用通过 `evl_put_element()` 归零时，进入 `evl_dispose_element()`：
   - 若处于 OOB、关中断或 workqueue 上下文，则仅将对象挂入可信回收队列，唤醒独立的 `evl_reclaim` 内核线程异步执行析构；
   - 析构时先撤销导出表槽位（递增代次并标为隐藏），随即注销 LKL `/dev/evl` 节点、撤销 `evl_rofs` 镜像节点，并向宿主发送单次异步通知（由 `evl_shell_wq` 后台执行 `device_unregister` 与 `kfree_rcu`）。可信侧**当场完成 `fac->dispose()` 并释放容器内存**（因此各子系统原来的 `kfree_rcu(obj, element.rcu)` 全部简化为直接 `kfree`），即使宿主工作队列被恶意阻塞或拖慢，也绝不会导致可信域内存泄漏或析构停滞。

### 4.3 权威 LKL `/dev/evl` 与域内标签 fd 体系：兼顾隔离与 OOB 确定性

将 `/dev/evl` 和 fd 表迁入 LKL 面临两个核心难题：**结构体 ABI 冲突**（宿主内核启用了 Dovetail 扩展，而 LKL 内部的 `struct file`/`files_struct` 是原生布局，不能直接跨边界解引用）以及**实时性能约束**（OOB 阶段的 `oob_read`/`oob_write`/`oob_ioctl` 绝不能去抢 LKL 的全局 CPU 锁或触发 `host0` RPC 切换）。`test_lkl_init` 给出的方案非常精巧——**“标量跨界 + 双轨快慢路径”**：

```mermaid
sequenceDiagram
    participant App as 可信用户态 (libevl)
    participant Sys as EVL 系统调用门 (syscall.c)
    participant FacLKL as factory_lkl.c
    participant Host0 as evl-lkl-boot (64KB OOB 栈)
    participant VFS as LKL evl_vfs.c (LKL RAM)

    Note over App,VFS: 路径 A：慢路径管理操作（以 lkl_open + lkl_ioctl(CLONE) 为例）
    App->>Sys: prctl(PR_OOB_SYSCALL, sys_evl_lkl_open, "/dev/evl/xbuf/clone", O_RDWR)
    Sys->>FacLKL: evl_lkl_sys_open() [force_inband_call，允许未 attach 线程调用]
    FacLKL->>Host0: evl_lkl_exec_in_host0(rpc_fd_open)
    Host0->>VFS: lkl_evl_fd_open(lkl_files, path) -> filp_open + fd_install
    VFS-->>Host0: 返回 raw_fd + 标量 node_token
    Host0-->>FacLKL: 返回 raw_fd + node_token
    FacLKL->>FacLKL: 分配 evl_domain_file（自 evl_lkl_heap）并回填 cookie 与 oob_mm->lkl_pfiles[raw_fd]
    FacLKL-->>App: 返回 tagged_fd = EVL_LKL_FD_TAG (1<<29) | raw_fd

    Note over App,VFS: 路径 B：实时 OOB 快路径（oob_read / oob_write / oob_ioctl）
    App->>Sys: prctl(PR_OOB_SYSCALL, sys_evl_write, tagged_fd, buf, len)
    Sys->>FacLKL: evl_get_file(tagged_fd) -> 校验 EVL_LKL_FD_TAG -> evl_lkl_get_file(raw_fd)
    FacLKL->>FacLKL: 硬自旋锁 O(1) 索引 oob_mm->lkl_pfiles->slots[raw_fd]<br/>零宿主 files_struct 接触 · 零 LKL CPU 锁 · 零 RPC 开销
    FacLKL-->>Sys: 返回 struct evl_file * (已增 crossing 引用)
    Sys-->>App: 直接执行 fops->oob_write() 并返回
```

围绕这套双轨机制，还有五项关键工程细节构成了完整闭环：

1. **完全隔离的标量边界**：`lkl/arch/lkl/kernel/evl_vfs.c` 导出的 12 个入口（`lkl_evl_vfs_init`、节点增删查、每进程 `files_struct` 分配与销毁、`fd_open/bind_cookie/anon/close/dup/fcntl`）跨边界只传递 `u64` 类型的 `node_token` 和 `domain_cookie`。LKL 内部的 `struct files_struct`、`struct file`、`dentry` 和 `inode` 全部驻留在 `EVL_MEM_LKL_RAM` 中；EVL 侧的 `evl_domain_file` 与每进程镜像表 `evl_lkl_proc_files` 则全部驻留在 `evl_lkl_heap` 中。`evl_get_file()` 彻底删除了对宿主 `fdget` 的调用，目标文件符号审计确认**零 `fd_install` / `fdget` / `alloc_chrdev_region` / `cdev_add` 宿主引用**。
2. **带标签 fd 与系统调用兼容拦截**：所有域内 fd 均叠加高位标签 `EVL_LKL_FD_TAG = (1 << 29)`，既与普通宿主 fd（通常为小整数）和 EVL 负数时钟 ID/`0` 彻底区分，又便于系统调用层快速分流。`libevl` 全面切换至新增的 8 个 `sys_evl_lkl_*` 接口（`open/close/ioctl/read/write/fcntl/dup/mmap_shm`）；同时，内核 `do_inband_syscall()` 中增加了 `maybe_handle_tagged_lkl_syscall()`，当已有代码对带标签的 LKL fd 直接发出标准 `read/write/ioctl/fcntl/close/dup/dup2/dup3` 系统调用时，也能透明路由至可信 LKL 前端，兼顾了迁移平滑性。
3. **无宿主 fd 的共享内存映射（`lkl_mmap_shm`）**：初始化阶段需要将 `evl_shared_heap` 映射到用户进程地址空间，但 `control` 节点如今只有 LKL fd 而无宿主 fd。`evl_lkl_sys_mmap_shm()` 先认证传入的 `ctlfd` 确属本进程以读写方式打开的 `/dev/evl/control` 域内 fd，随后在内核中用瞬态匿名文件调用 `vm_mmap()` 完成地址空间映射并立即 `fput()`，全程**不向宿主安装任何持久 fd**。
4. **防死锁的两段式文件释放机制**：当 `lkl_close()` 或进程退出在 LKL 内部触发 `__fput()` 时，回调 `evl_lkl_on_file_release(cookie)` 处于 `evl-lkl-boot` 的 OOB 栈上，绝不能直接睡眠或执行 `fops->release()`。因此回调仅在硬自旋锁下将 `evl_domain_file` 摘出并挂入待释放队列；由本次 RPC 调用者在释放 `lkl_exec_mutex` 前独占收走，并在退出锁后递减 `df->refs`（`refcount_t`）。如果此时同一进程的另一线程正阻塞在 `lkl_read()` 或 `lkl_ioctl()` 上，`lkl_close()` 会立刻返回而不陷入 `D` 状态死锁，待阻塞线程退出并递减最后一个引用时，再安全执行 `fops->release()` 与内存归还。
5. **匿名内部对象统一收口与清晰的 `fork()` 语义**：不仅 `factory` 克隆出的公共/私有对象改走 LKL fd，`clock.c` 的 `[evl-timerfd]` 与 `net/dev.c` 的 `[evl-netdev]` 也通过 `evl_lkl_install_anon_file()` 统一收口到进程专属 LKL `files_struct` 中。进程退出时由 `evl_flush_oob_mm()` 自动销毁 `lkl_pfiles` 与 LKL 侧文件表，杜绝资源泄漏。此外，当进程调用 `fork()` 创建新 `mm` 时，`init_oob_mm_state()` 会显式将子进程的 `lkl_pfiles` 清零——**子进程不继承父进程的域内 LKL fd**，访问残留 fd 会收到 `-EBADF`，必须重新 `evl_init()` 按需获取权限，从设计上杜绝可信句柄跨进程隐式扩散。

### 4.4 宿主侧只读降权视图：sysfs 无锁快照与 `evl_rofs` 只读镜像

在将可信控制面彻底迁入 LKL 之后，系统并没有粗暴地让宿主侧“失明”，而是为普通监控工具、运维命令和只读消费端保留了两套严格受控、绝对不可写的只读观测接口：

#### 1. sysfs 侧：零锁、零 pin 的奇偶序号静态快照（`factory_linux.c` + `factory_core.c`）

- 宿主壳设备显式设置 `dev.devt = 0`，不再注册任何宿主字符设备，因而 `devtmpfs` 绝不会自动生成可写的 `/dev/evl` 节点。
- 当可信对象状态在可信路径上发生变化（如 `set_evl_state()`、设置配额周期、更新时钟补偿、更新 `xbuf` 环形缓冲区水位或对象首次提交的 `fac->sample()` 回调）时，可信侧在导出槽中预先格式化好文本，并按 **seqlock 协议**发布：写前将序号 `seq` 置为奇数，写入文本与有效位，写完置为下一个偶数。
- 宿主进程读取 `/sys` 文件时，`evl_host_show()` 仅凭外壳上的 `export_id + gen` 反复采样导出槽，只有前后两次读到同一个偶数序号才拷贝文本返回（最多重试 8 次，撕裂则返回 `-EAGAIN`）。整个过程**无需持有任何实时锁，无需 pin 住活对象，也不触发任何状态副作用**。
- 安全收口措施：
  - 所有宿主写控制属性（`control/state`、`quota_period`、`clock/*/gravity`）保留 `DEVICE_ATTR_RW` 但函数体直接返回 `-EROFS`（让上层工具能明确区分“权限不足”与“内核拒绝不可信控制”）；网络四项属性则直接改为只读 `DEVICE_ATTR_RO`。
  - 隐含内部宿主标识或需要加锁探测的属性（`thread/*/pid`、`thread/*/wchan`、`monitor/*/state`）被直接移除；`thread` 统计采样去掉了会推进 `lastperiod` 记账窗口的写副作用。

#### 2. `/dev/evl` 侧：自动挂载只读镜像文件系统 `evl_rofs`（`factory_rofs.c`）

为了保持传统路径习惯同时杜绝宿主通过 `/dev/evl` 注入写入或克隆操作，系统实现了专用的只读内存文件系统 `evl_rofs`：

- **无感自动挂载**：启动期在 `devtmpfs` 根目录下创建 `/dev/evl` 并置 `S_AUTOMOUNT` 标志；宿主侧一旦访问 `/dev/evl`，VFS 自动挂载标志为 `SB_RDONLY | SB_NOEXEC | SB_NOSUID` 的 `evl_rofs` 实例（目录权限 `0555`、节点权限 `0444`，设备号 `0, 0`）。
- **与 LKL 权威目录动态同步、严守隐私**：每当 LKL `/dev/evl` 注册或注销单例节点、克隆节点或公开元素（`EVL_CLONE_PUBLIC`）时，同步向 `evl_rofs` 镜像表发布或撤销；私有元素永不进入 LKL `/dev/evl`，也永不出现在 `evl_rofs` 中。
- **纵深只读防线**：
  - 打开检查直接拒绝任何携带 `FMODE_WRITE`、`O_WRONLY`、`O_RDWR`、`O_CREAT`、`O_TRUNC`、`O_APPEND` 的请求，返回 `-EROFS`——**即使调用者是持有 `CAP_DAC_OVERRIDE` 的 root 用户也不例外**。
  - 目录不支持创建/删除/改名，文件不实现 `write` 与 `mmap`，对 `clone` 节点或任何非白名单 ioctl（包括 `EVL_IOC_CLONE`、设置时钟、创建定时器等）一律返回 `-EROFS`。
  - 仅放行显式白名单内的只读查询 ioctl（`GET_COREINFO`、`GET_CPUSTATE`、`GET_RES`、`GET_TIME`、`GET_SCHEDPARAM`、`GET_STATE`），并对 `EVL_CTLIOC_SCHEDCTL` 提供专用的单次拷贝只读入口 `evl_control_schedctl_ro()`，只允许 `evl_quota_get` / `evl_tp_get`，从根本上杜绝用户态内存 TOCTOU 双重读取绕过检查的风险。
  - **防资源耗尽的瞬态绑定与有界 `poll` pin**：空闲打开的宿主只读 fd 绝不长期 pin 住可信对象或占用可信 `bindings[]` 槽位；`read` 与白名单 `ioctl` 仅在单次调用瞬间建立临时绑定，调用结束立刻解绑；对于必须跨调用维持等待队列的 `poll()`，采用首次调用时按需延迟绑定，并设置严格的全局上限（`EVL_ROFS_MAX_POLL_PINS = 128`）且屏蔽所有可写事件掩码（`EPOLLOUT` 等），防范不可信宿主通过大量打开只读 fd 耗尽可信域资源。

### 4.5 外围子系统与用户态的协同改造

围绕上述架构，`linux-evl` 外围模块与 `libevl` 完成了全栈一致性适配：

- **内核外围模块**（`control`、`clock`、`thread`、`xbuf`、`monitor`、`net`、`sched/quota`、`observable`、`proxy`）：所有原有实时核心算法、同步原语与 ioctl 协议语义保持不变；统一完成“快照发布点前移至可信写入处、sysfs 读改为 `evl_host_show()`、写入口降权或移除、析构去掉 `element.rcu`、匿名 fd 迁入 LKL”的收口改造。
- **用户态 `libevl`**：在 `include/evl/syscall.h` 与 `lib/syscall.c` 新增 9 个客户端封装（`lkl_open`、`lkl_close`、`lkl_ioctl`、`lkl_read`、`lkl_write`、`lkl_fcntl`、`lkl_dup`、`lkl_dup2`、`lkl_mmap_shm`），并将 `sys.c`、`thread.c`、`clock.c`、`timer.c`、`sem.c`、`mutex.c`、`event.c`、`flags.c`、`observable.c`、`net.c`、`tracing.c` 全部接入可信 LKL fd 通道（含修正 `F_SETFD` 使用 `FD_CLOEXEC` 与 `atfork` 清理逻辑）。

---

## 5. 验证闭环、架构价值与边界说明

### 5.1 多层次自动化自检与实机验证体系

为确保这套跨三仓库的底层重构具备高可信度，系统在内核启动路径内置了双模式自检，并在 QEMU + BusyBox 环境下完成了端到端实机验证：

1. **默认启动必过：8 项 Factory + LKL VFS 综合自检（`evl_factory_self_check`）**  
   在 `EVL_STAGE_SEALED` 落锁前自动执行，依次覆盖：重复 `abort` 幂等析构、最后 `put` 后重复 `dispose`、OOB/异步 `reclaim` 不等宿主拆壳、seqlock 快照撕裂防护、公开元素同步发布到 LKL `/dev/evl` 与 `evl_rofs` 并同步退订、LKL VFS `open/dup/fcntl/close` 引用计数语义（含私有匿名 fd 永不暴露且 `dup` 保持存活）、以及封存策略校验（宿主 `clone` 返回 `-EROFS`、LKL `clone` 放行、封存后新增工厂返回 `-EPERM`）。
2. **按需压测开启：6 项 LKL 运行时边界自检（内核参数 `evl.lkl_selftest=1`）**  
   由于包含会占满 32 个 worker 的线程池耗尽压力测试，默认关闭以避免干扰正常后台任务；显式开启时验证：高半区 `vmap` 内存边界与多阶页往返、内存/线程池/内核线程三重封锁均严格返回 `-EPERM`、EVL→LKL 定时器触发精度、并发 `thread_join` 与 32/32 池耗尽非阻塞返回、LKL 内部系统调用、以及 >16 KB 深递归栈压测与全部 34 枚 64 位栈底金丝雀完整无损。
3. **构建与静态符号审计**  
   - `lkl.o` 零警告编入 `lkl_blob.o_shipped`，符号审计确认外部未解析符号仅剩 `lkl_printf`/`lkl_bug`，`GOTPCREL == 0`、`xmm == 0`；
   - `factory_lkl.o`、`file.o`、`factory_linux.o` 符号审计确认零宿主 `fd_install` / `fdget` / `alloc_chrdev_region` / `cdev_add` 依赖；
   - `libevl` 全部核心文件在 `-Wall -Wextra -Werror` 下零警告通过；
   - QEMU 实机用户态端到端测试覆盖 `evl_init`、`evl_attach_self`、`xbuf`（公/私）、`oob_write`/`read`、`lkl_dup`/`dup2`/`fcntl`、信号量、定时器、多进程 fd 隔离、进程退出自动回收，以及宿主 `evl_rofs` 只读拒绝与白名单查询，全程零 `BUG`/`Oops`/`WARNING`。

### 5.2 面向第三方阐述的核心价值与当前契约边界

向外部合作方或评审专家介绍本阶段成果时，可以总结为以下三点核心价值与明确边界：

- **可信域运行时底座已完整跑通**：EVL 不再只是“借壳运行在 Linux 里的调度器”，而是拥有了独立登记的物理内存视图、自带硬件保护页的常驻 OOB 线程池以及可在内部独立运行的完整 LKL VFS 引擎，为下一阶段叠加硬件页保护（PKS/EPT/独立页表）扫清了最关键的软件边界障碍。
- **控制面与数据面实现彻底“拆墙”**：不可信宿主 Linux 既拿不到可信对象指针、也改不动实时核控制状态与设备树，连 `/dev/evl` 和进程打开文件表都已完全收归可信域管辖；与此同时，OOB 实时快路径依靠每进程私有镜像表保持 O(1) 确定性，没有因为安全隔离牺牲实时性能。
- **需要明确告知使用方的行为边界**：
  1. **`fork()` 不继承域内 fd**：子进程创建时自动清空 `lkl_pfiles`，需要重新调用 `evl_init()` 并按需打开或创建可信对象；
  2. **宿主不可控原则**：原有通过宿主写 `/sys/class/evl/...` 启停核心、调整时钟补偿或配额周期，以及通过普通 `open("/dev/evl/...", O_RDWR)` 克隆/操作 EVL 设备的做法均已按安全策略禁用（返回 `-EROFS`），可信应用需统一通过新版 `libevl`（`lkl_*` + `oob_*`）接入。
