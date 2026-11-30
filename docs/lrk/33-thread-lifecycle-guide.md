# thread.c 源码导读：从创建、运行事件到退出和回收

本文以 `linux-evl` 提交 `458f163d438624027b464c183f76039885bb9e60` 为准，配套 libevl 为 `07eeff23e0b818d3d4cc5f544ff6ed27276a70e6`。分析日期：2026-11-16。本文讲当前代码的机制；改造历史、风险证据和后续建议见 [thread 改造复盘](32-thread-change-review.md)。

主文件是 [kernel/evl/thread.c](../../linux-evl/kernel/evl/thread.c)，结构体在 [include/evl/thread.h](../../linux-evl/include/evl/thread.h)，用户 ABI 在 [thread-abi.h](../../linux-evl/include/uapi/evl/thread-abi.h)。本文沿生命周期解释全部 101 个不同函数名，包括 stats_show 的两个配置实现，并介绍 thread.h 中的辅助函数和宏。相关子系统只展开理解 thread 所需的结构与接口，不逐个解释整个 Linux 内核的所有被调用函数。

建议第一次顺序读到第 12 节，第二次结合第 14 节函数索引逐个定位源码。文中的“事件”包括资源到达、定时器到期、控制请求、信号、异常、调试、迁移和退出；不是只有中断才算事件。

## 阅读导航

- [1. 先建立线程的整体模型](#section-1)
- [2. 核心数据结构：先认字段，再看函数](#section-2)
- [3. 状态位与锁：读函数前必须掌握的语法](#section-3)
- [4. 创建用户线程：从 libevl 到完成绑定](#section-4)
- [5. 创建内核线程与 root 线程](#section-5)
- [6. 开始运行：调度属性、阶段切换与控制入口](#section-6)
- [7. 正常运行中的事件：等待、时间到期、唤醒与挂起](#section-7)
- [8. 非正常控制事件：kick、demote、取消与健康通知](#section-8)
- [9. Linux/Dovetail 事件：线程仍然是 Linux task](#section-9)
- [10. 运行时观测：线程 fd、sysfs 和统计](#section-10)
- [11. 退出与销毁：沿三条来源汇合](#section-11)
- [12. thread.h 的小函数和宏：容易被漏读的部分](#section-12)
- [13. 用一个完整实例串联前面的函数](#section-13)
- [14. 按源码顺序的完整函数索引](#section-14)
- [15. 读完后用这些问题检查理解](#section-15)

<a id="section-1"></a>

## 1. 先建立线程的整体模型

### 1.1 一个用户线程，两套调度关系

EVL 用户线程不是新建一个与 Linux 无关的 CPU 执行上下文。用户程序先有一个 Linux task，再 attach 一个 evl_thread 扩展。两者通过 Dovetail 绑定：

```mermaid
flowchart LR
    U[用户态执行流] --> T[Linux task_struct]
    T --> O[Dovetail oob_thread_state]
    O --> E[evl_thread]
    E --> A[altsched.task 指回 Linux task]
    E --> R[所属 evl_rq]
    E --> S[用户共享 sstate]
    E --> F[element 与命名空间]
    E --> N[固定通知记录]
```

inband 时，执行依赖 Linux 调度和服务；oob 时，EVL 调度决定该执行流何时运行。切换 stage 不等于换一个身份：已经 attach 的线程在 inband 仍有 evl_thread，也仍通过 evl_may_control 检查。

三个名称要区分：

- `current`：Linux 当前 task。
- `evl_current()`：当前 task 绑定的 EVL 扩展，普通任务为 NULL。
- `this_evl_rq()->curr`：本 CPU 的 EVL 调度器当前对象；Linux 正在运行时通常是 root 占位线程。

因此 inband 上这几个“当前”不一定指同一对象。evl_current_rq 取得当前 task 的 EVL rq，也不能直接当成当前物理 CPU 的 rq。

### 1.2 三种线程

| 类型 | 谁分配对象 | 初始化/映射路径 | 结束方式 |
|---|---|---|---|
| 用户线程 | thread_factory_build 中 kzalloc | evl_init_thread → map_uthread_self | detach、Linux exit/exec，最终 kfree_rcu |
| EVL 内核线程 | 驱动/子系统提供嵌入 evl_kthread 的存储 | evl_run_kthread 宏 → __evl_run_kthread → trampoline | cancel/join；外部拥有者释放容器 |
| root 线程 | 每 CPU evl_rq 内嵌 | sched/core.c 的 init_rq | 核心/运行队列清理路径，不走普通用户 clone |

root 是 EVL 调度器中的 Linux 执行占位者，不是通过 evl_attach_self 创建的业务实时线程。

### 1.3 五个不能合并的时间点

1. 当前 task 解除 EVL 绑定。
2. EVL 线程从队列移除并进入 ZOMBIE，调度资源已拆除。
3. 所有文件、命名空间临时操作等引用释放，进入 dispose。
4. 通知和其他异步使用全部结束。
5. 对象内存真正回收，用户线程还可能经过 RCU 延后。

用户程序关闭自己的 fd 不一定触发第 1 步，因为活线程还有运行生命周期引用；线程退出也不一定立即触发第 3 步，因为别人可能仍持有 fd。读后面的函数时，始终问它推进到哪个时间点。

<a id="section-2"></a>

## 2. 核心数据结构：先认字段，再看函数

### 2.1 evl_init_thread_attr：初始化输入包

它位于 thread.h，用来描述“准备建立什么线程”，不是运行中的状态。

| 字段 | 含义与使用 |
|---|---|
| affinity | 允许的 CPU 集合；初始化时与 evl_cpu_affinity 相交 |
| observable | 可选的健康事件发布对象；没有则为 NULL |
| flags | USER、ROOT 等初始属性；普通非 root 初始加入 DORMANT 和 INBAND |
| sched_class | 初始调度类；用户构建先用 weak，内核宏默认 FIFO，root 用 idle |
| sched_param | 和调度类匹配的内核参数 union，例如 FIFO 优先级 |

evl_init_thread 读取它建立长期对象，不把这份临时属性结构作为线程运行时的权威状态保存。

### 2.2 evl_thread：每个字段为什么存在

这里的“共享”通常指多个内核执行路径会访问，不表示对用户态开放。

| 字段 | 职责 | 生命周期/同步要点 |
|---|---|---|
| lock | 线程级硬自旋锁 | 保护线程归属与状态访问；需要跨 stage 正确使用 |
| lock_key | lockdep 动态分类键 | 非 root 初始化注册，正常 uninit 注销 |
| rq | 线程所属运行队列 | 迁移会改变；取 rq 锁前通常先稳定 thread->rq |
| base_class | 用户设置的基础调度类 | GET_SCHEDPARAM 看基础属性 |
| sched_class | 当前有效调度类 | PI/PP 可能使其与基础类不同 |
| bprio | 基础优先级 | 调度参数设置的结果 |
| cprio | 当前有效优先级 | 可受优先级继承/上限影响 |
| wprio | 加上类权重后的优先级 | 跨类排序、等待队列排序使用，不等于用户输入的优先级 |
| boosters | 引起当前提升的 mutex 链 | 由 PI/PP 机制维护，按影响优先级组织 |
| wchan | 当前等待的通道 | 指向资源队列/互斥锁的通用等待部分；不是 Linux wait_queue_head |
| wait_next | 等待队列节点 | 资源层负责挂接/摘除，thread 层改变阻塞状态 |
| rtimer | 单次资源等待/延时定时器 | 超时回调解除 DELAY/PEND |
| ptimer | 周期定时器 | 周期到期解除 WAIT；与 rtimer 用途不同 |
| rrperiod | RR 时间片长度 | 不等于 ptimer.interval；RR 定时器实际位于 rq |
| state | 当前状态位与属性 | 和 rq 的调度操作共同维护，见第 3 节 |
| info | 唤醒原因和待处理请求 | TIMEO、BREAK、CANCELD 等，不能拿 state 的位直接解释 |
| quota | 所属 quota 组指针 | CONFIG_EVL_SCHED_QUOTA 下存在 |
| quota_expired | 预算耗尽列表节点 | quota 类使用 |
| quota_next | quota 组成员节点 | 与预算队列节点不是同一用途 |
| tps | 所属 TP 分区 | CONFIG_EVL_SCHED_TP 下存在 |
| tp_link | TP 线程列表节点 | 调度类管理 |
| rq_next | 调度队列节点 | READY/策略队列操作使用；不表示线程全局注册 |
| next | 全局线程链表节点 | thread_list_lock 保护 |
| mm_next | 同 mm EVL 线程链表节点 | oob_mm->lock 保护；ptrace 找兄弟线程用 |
| ptrace_next | ptrace 停止队列节点 | 与 mm_next 分开，只有进入相应调试协议时使用 |
| ptrace_seq | 当前调试同步轮次 | 识别旧/新一轮释放，0 有特殊语义 |
| altsched | Dovetail 切换上下文 | task、active_mm、borrowed_mm；见 §2.6 |
| local_info | 当前线程的内部标志 | SYSRST、IGNOVR、INFAULT |
| wait_data | 等待操作的临时数据指针 | 由具体等待协议解释，thread.c 不定义所有负载类型 |
| poll_context.table | 当前 poll 等待表 | 用户线程清理时 evl_drop_poll_table 回收 |
| poll_context.generation | poll 表对应的 group 代次 | 与 group->generation 比较，判断监视点表是否需要重建 |
| poll_context.nr | poll 监视点表的条目数 | 由 poll 子系统分配/重建表时更新 |
| poll_context.active | 本次已挂接到文件的活动监视点数 | 撤销 poll 登记时按该数量清理；不是线程可运行标志 |
| held_mutex_count | 持锁计数 | 用于锁一致性/HM 等检查，不取代 owned_mutexes |
| inband_wakeup | 切回 inband 的固定通知 | WAKE_TASK；cookie 为 Linux task |
| inband_signals | 待发 Linux 信号的固定通知 | 合并位和 SIGDEBUG 原因码；退出前需结束使用 |
| restart_expires | 睡眠重启截止日期 | clock_sleep 使用的可信私有副本 |
| stat.isw | 切到 inband 的次数 | 统计计数，不是当前 stage |
| stat.csw | EVL 上下文切换次数 | 调度核心更新 |
| stat.sc | EVL 系统调用次数 | 系统调用尾部更新 |
| stat.rwa | 远程唤醒计数 | 从另一 rq 唤醒时增加 |
| stat.account | 执行时间账本 | total/start，随运行队列切换累计 |
| stat.lastperiod | sysfs 上次统计采样位置 | 服务于相邻查询，不参与调度预算 |
| sstate | 用户共享状态地址 | USER 分配；包含发布状态和 PP 输入；不是整个 evl_thread 的映射 |
| owned_mutexes | 当前拥有的 mutex 链 | 清理时丢弃所有权，可能改变优先级/运行队列 |
| element | 通用对象身份、设备和引用基础 | 含 Linux 成员，不能因嵌入 evl_thread 就认为全部可信独立 |
| affinity | EVL CPU 亲和性副本 | 初始约束；迁移路径仍可能修改 |
| exited | Linux completion | join 等待的完成点；当前顺序存在复盘 R2 |
| raised_cap | attach 时实际提升的 capability 集合 | detach 时只撤销本次记录的提升 |
| kill_next | 批量取消的临时链表节点 | 与全局 next 不同，killall 暂存对象用 |
| oob_mm | 所属进程/mm 的 EVL 状态 | 连接兄弟线程、ptrace barrier 和 owned elements |
| observable | 线程健康事件发布对象 | 可选；读写/poll 线程 fd 时转给它 |
| name | 独立分配的线程名字 | uninit 时释放，早于最后 element 引用；与 element.devname 不同 |

不要用字段在 C 结构中相邻来推断它们共享同一个所有权规则。尤其 name、sstate、element、Linux task 的释放时点各不相同。

### 2.3 evl_kthread：内核调用者提供的外壳

| 字段 | 含义 |
|---|---|
| thread | 内嵌 EVL 调度对象 |
| done | 启动准备完成的 Linux completion；不是退出 completion |
| threadfn | 真正的内核线程主函数 |
| status | map/switch 的启动结果，创建者据此决定是否放行 |
| arg | 传给 threadfn 的私有参数 |
| done_notify | 在 oob 登记、inband complete(done) 的记录 |

调用者常把它再嵌在设备上下文中。thread_factory_dispose 不 kfree 非 USER 线程；调用者依赖 join 之后自行释放外壳。这正是“完成后不得再访问对象”必须成立的原因。

### 2.4 用户可见的两个结构

`__evl_thread_sstate` 是共享页上的小对象：shdr 保存对象头/fundle，state、info 是发布副本，pp_pending 是与优先级上限锁快路径有关的用户输入。同步函数不会复制整个内核对象。

`evl_thread_state` 是 GET_STATE 的返回包：eattrs 是有效调度属性；cpu 和 state 应分别表示 CPU、状态位；isw/csw/sc/rwa 是统计计数，xtime 是累计执行时间。当前实现错误地把 CPU 再次填入 state，详见复盘 R5。

`evl_sched_attrs` 描述用户 ABI 调度参数：sched_policy、sched_priority，以及 RR 时间片、quota 组或 TP 分区的 union。`union evl_sched_param` 是内核调度类使用的参数包，不能把两者当同一个结构直接解释。

### 2.5 thread.c 的局部快照

`evl_thread_sched_snap` 含 cpu、bprio、cprio、16 字节 class_name 和 64 字节 class_info。后者当前已经是格式化字符串，说明这仍不是纯数值跨域接口。

`evl_thread_stats_snap` 在 RUNSTATS 配置下定义：四个计数器加 total、exectime、account。account 表示统计区间长度，exectime 表示区间内执行量，外层 show 用二者计算使用率。

wchan 没有另定义结构，只使用 256 字节字符数组拷贝通道名。局部快照的存在不证明栈已经与 Linux 隔离。

### 2.6 与 thread 紧密相连的外部结构

| 结构与源码 | thread 所依赖的内容 |
|---|---|
| [oob_thread_state](../../linux-evl/include/asm-generic/evl/thread_info.h) | thread 指针、subscriber、preempt_count；evl_current 读取 thread，任务初始化清空它们 |
| [oob_mm_state](../../linux-evl/include/asm-generic/evl/mm_info.h) | flags、ptrace_wait、ptrace_seq、ptrace_queue、elements、threads、lock、scope；把同地址空间的线程和对象连起来 |
| [dovetail_altsched_context](../../linux-evl/include/linux/dovetail.h) | task 是执行载体，active_mm 是活动地址空间，borrowed_mm 表示借用状态；由 Dovetail 切换协议管理 |
| dovetail_migration_data | task 和 dest_cpu；当前 thread 回调主要用 task，真正 rq 修正在重新入 oob 时发生 |
| [evl_rq](../../linux-evl/include/evl/sched.h) | lock、curr、各调度类队列、root_thread、统计、重调度信息、RR/watchdog/inband 定时器 |
| evl_sched_class | enqueue/dequeue/requeue、参数设置/查询/检查、迁移、kick、show 等方法；thread.c 负责调用类接口 |
| [evl_wait_channel](../../linux-evl/include/evl/wait.h) | lock、owner、requeue_wait、wait_list、name；是 mutex 和等待队列的共同协议 |
| evl_wait_queue | flags 指定 FIFO/优先级顺序，clock 决定超时域，wchan 保存通道 |
| [evl_timer](../../linux-evl/include/evl/timer.h) | 连接 clock、rq、到期处理器与日期/周期；thread 内嵌 rtimer、ptimer |
| [evl_account / evl_opt_counter](../../linux-evl/include/evl/stat.h) | 执行时间账本与可选计数；关 RUNSTATS 后实现退化，不能假定统计始终有效 |
| [evl_element](../../linux-evl/include/evl/factory.h) | factory、scope/ns_node、minor/clone_flags、cdev/dev/devname、fpriv、put_call、flush/hash/owned/rcu；共同承担身份、设备、引用和回收 |
| evl_factory | build/dispose、fops、属性组、设备数量及内部设备/名称管理；evl_thread_factory 是该类型的一个实例 |
| [evl_inband_notify / evl_notify_event](../../linux-evl/include/evl/inband_notify.h) | 前者是可信队列记录，后者是传给消费者的副本；含类型、cookie、位集合、值，CALL 另有函数入口 |

源码还使用 task_struct、mm_struct、cred、file、device、completion、pt_regs、kernel_siginfo、sched_param 等 Linux 类型。本文解释它们在调用边界上的作用：task/mm 提供执行和地址空间，cred 用于映射时能力处理，file/device 用于找到 element，completion 用于 inband 等待，pt_regs 提供异常现场，kernel_siginfo/sched_param 是交给 Linux 的参数。它们不因被 EVL 使用而自动成为已隔离对象。

<a id="section-3"></a>

## 3. 状态位与锁：读函数前必须掌握的语法

### 3.1 state、info、local_info 是三套位空间

| 字段 | 重要位 | 如何理解 |
|---|---|---|
| state | USER、ROOT、WEAK、OBSERV | 线程属性或调度类别信息 |
| state | DORMANT、INBAND、PEND、DELAY、WAIT、SUSP、FREEZE | 阻塞/阶段条件，可以同时存在 |
| state | READY、ZOMBIE、BOOST、RRB、PTRACE | 队列资格、退出、提升、RR、调试状态 |
| state | WOSS/WOLI/WOSX/WOSO、HMSIG/HMOBS | 健康监视模式与投递方式 |
| info | TIMEO、RMID、BREAK、BCAST、NOMEM | 本次等待的结束原因 |
| info | KICKED、CANCELD、WCHAN、SCHEDP | 待执行的阶段降级、取消、等待队列重排、Linux 参数传播 |
| info | PIALERT、SIGNAL、SXALERT | 同步/诊断协议的附加标记 |
| local_info | SYSRST、IGNOVR、INFAULT | 系统调用重启、周期超时忽略、异常递归保护 |

WAIT_MASK = PEND | DELAY | WAIT；HOLD_MASK = DORMANT | FREEZE | SUSP；BLOCK_MASK 再加 INBAND。SUSP 是 LAZY_MASK 的成员：为了先处理 Linux 信号，KICKED 线程可能暂时可运行，真正挂起延后生效。

READY 不是“此刻正在 CPU 上执行”。应结合 rq->curr、队列和调度类预算理解。也不能见到一个阻塞位就断言绝不入队，KICKED 加 lazy suspend 是特例。

### 3.2 常见锁顺序

`evl_get_thread_rq(thread, flags)` 先获取 thread->lock 并保存/关闭硬中断，再读取 rq，获取 rq->lock。对应 put 反向释放。前者防止读取 rq 后目标迁移，后者保护调度器共享状态。

资源等待常见顺序是 wchan->lock → thread->lock → rq->lock。若已有 thread 锁再直接等待 wchan 锁，会与资源路径构成 ABBA，所以 evl_get_thread_wchan 使用 trylock、暂放 thread 锁、重试。

thread_list_lock 保护全局注册链和计数，不保护名字直到最终释放；oob_mm->lock 保护进程内链表及 ptrace 协议。引用计数保护对象容器，不等于加锁，也不自动保护提前释放的成员。

函数名带 `_locked` 表示调用者承担锁前提，绝不是编译器自动加锁。很多函数只置重调度标记，调用者还要在正确位置调用 evl_schedule。

### 3.3 执行上下文决定哪些操作可做

| 路径 | 常见上下文 | 阅读时要检查什么 |
|---|---|---|
| 初始化、attach、设备发布、最终销毁 | inband 任务上下文 | 可以有可睡眠分配和 Linux 服务，但可信对象仍必须受保护 |
| sleep_on、delay、周期等待 | 已绑定的 oob 线程上下文 | 可以让出执行；不能在 IRQ 上下文或禁止抢占时任意阻塞 |
| timeout/periodic 回调 | oob 定时器处理上下文 | 只修改状态、请求重调度，不执行 Linux 等待 |
| wakeup、hold/release、调度属性修改 | 依各入口可来自不同 stage | 使用硬锁和 rq 协议，注意函数是否负责 schedule |
| 通知的 post | 可信生产者，可能 oob 或 inband | 记录请求；inband 且中断条件允许时可立即同步投递 |
| 通知的实际消费者 | inband 中断上下文 | 不能因属于 inband 就假定可以睡眠；workqueue 是另一个执行阶段 |
| 通知 drain、join | inband 可睡眠任务上下文 | 可能等待；不能持实时路径所需硬锁调用 |
| sysfs show | inband 任务上下文 | 门内拿可信锁，外层做显示；不是全部工作都在锁外 |
| trap/mayday | Dovetail 给定的异常/中断状态 | 留意硬中断开关和 NMI 特例，不能套普通 syscall 上下文 |

`inband_context_only()`、`oob_context_only()` 等检查帮助发现误用，但不是访问权限验证，也不替代对参数和生命周期的校验。

<a id="section-4"></a>

## 4. 创建用户线程：从 libevl 到完成绑定

### 4.1 用户库入口与整体调用链

```text
已有 Linux 用户线程
  evl_attach_self / evl_attach_thread
    evl_init：初始化连接，共享内存及内存锁定等
    evli_attach_thread
      evl_create_element(thread)
        factory ioctl_clone_device
          检查 RUNNING，拷贝 clone 请求，激活 oob mm
          thread_factory_build
            evl_init_user_element
            可选 observable
            evl_init_thread
            map_uthread_self
            加 namespace、运行引用
          create_element_device，发布 fd / 设备
    TLS 保存 fd、fundle、sstate 地址
    读取 pthread 调度属性，oob ioctl 设置本线程参数
```

libevl 并不是只调用一次 clone 就结束。内核初始使用 weak/0；用户库成功绑定后再把已有 pthread 的策略转换成 EVL 调度参数。失败分支也必须分别考虑用户库、factory 和 thread 内部已经获得了哪些资源。

### 4.2 thread_factory_build：创建流程的组织者

它接收 factory、用户名字、用户属性指针、clone 标志和共享状态偏移输出地址。当前线程类型没有使用 u_attrs 形成复杂用户属性包，而是在内核构造 iattr。

顺序如下：

1. 已有 evl_current 则返回 EBUSY，禁止同一 task 重复绑定。
2. 验证支持的 clone 标志；检查当前 mm 的 EVL 激活状态。
3. kzalloc evl_thread，初始化通用 element 和名字。
4. 若要求 OBSERVABLE，创建附属 observable。公开线程的 observable 本身不另公开，但调整 SHAREABLE 使作用域匹配。UNICAST 单独出现而没有 OBSERVABLE 时拒绝。
5. iattr 使用 USER、cpu_possible_mask、weak 类和优先级 0，调用 evl_init_thread。
6. 调用 map_uthread_self，把它绑定到 current。
7. 返回 sstate 偏移，把线程加入 namespace，并把 fundle 发布到 sstate 头。
8. 增加运行生命周期引用，使最后一个文件关闭也不销毁活线程。
9. 用 lkl_evl_strncpy 生成 Linux comm，调用 set_task_comm 和 proc_comm_connector。

它返回 evl_element，设备和 fd 的最终发布仍由 factory 完成。**线程已经完成映射，不等于设备发布一定成功。** 这解释了 dispose 为什么有“非 ZOMBIE、当前线程构造失败”的分支。

### 4.3 evl_init_thread：初始化调度对象，不创建 Linux task

输入是调用者已提供的 evl_thread 存储、iattr、可选 rq 和名字格式。它运行在 inband，因为需要分配名字等资源。

若没有指定 rq，先计算 iattr.affinity 与 evl_cpu_affinity 的交集，从中选择初始 rq；没有可用 CPU 则失败。随后分配 name，设置 affinity、rq、state 和初始优先级/标志，初始化通知、链表、锁、exited，清空 poll、stat 和 altsched。

rtimer 绑定 timeout_handler，ptimer 绑定 periodic_handler。用户线程和内核线程选择不同 timer gravity。然后初始化调度类相关状态，设置初始策略，注册 lockdep 键，完成 trace。

注意两个容易误读的地方：它不会分配整个 evl_thread；它也不是清零整个结构。调用者和它共同承担初始化责任，不能随意传入未满足约定的垃圾对象。

内部失败时会销毁两只定时器、释放 name；而“该函数已经成功，后续映射失败”的回滚由另一条路径承担。

### 4.4 map_uthread_self：把对象绑定到 current

首先检查 `current->mm->def_flags & VM_LOCKED`，要求内存锁定前提；再从 evl_shared_heap 分配零初始化 sstate。

接着 prepare_creds，通过 add_u_cap 补充 SYS_NICE、IPC_LOCK、SYS_RAWIO，并记入 raised_cap，commit_creds。代码从这里开始假定映射不会再失败，因此 capability 回滚设计依赖这个假设。

然后保存 sstate，调用 pin_to_initial_cpu，初始化 altsched 和通知 cookie，设置 task 的 oob thread 指针及 oob_mm，启用 Dovetail alternate scheduling，登记到全局/mm 链表，解除 DORMANT，发布 sstate。

初始 INBAND 条件仍在，解除 DORMANT 并不自动保证线程已经在 oob 执行；后续 oob 调用承担阶段切换。

当前 prepare_creds 失败会漏掉尚未保存到 thread 的 sstate；见复盘 R6。讲解正常流程不能掩盖这个错误分支。

### 4.5 创建期间的辅助函数

| 函数 | 具体职责、边界 |
|---|---|
| add_u_cap | 原先不具备 capability 时才提升，并在 raised_cap 记账；不能把原有权限误记为本次新增 |
| drop_u_cap | 清理时仅撤销 raised_cap 记录的位，更新记录；由准备好的新 cred 承载变化 |
| pin_to_initial_cpu | 将 task_cpu 当初始提示，约束范围和 affinity，再设置 Linux CPU 亲和性、迁移 EVL rq；不是之后所有迁移的唯一入口 |
| set_oob_threadinfo | 把当前任务的 Dovetail state->thread 设为该对象，使 evl_current 能找到它 |
| set_oob_mminfo | 保存当前 mm 的 Dovetail EVL 状态地址 |
| set_inband_notify_target | 在 altsched 初始化后、启用 dovetail 前，为唤醒和信号记录设置 task cookie |
| enqueue_new_thread | thread_list_lock 下加入全局链表、增加计数；若有 oob_mm，再加入进程线程链；不等于加入 runnable 队列 |
| arch_inband_task_init | Linux 创建 task 时初始化 oob_thread_state，清 thread/subscriber/preempt_count；不是 attach |
| discard_unmapped_uthread | 映射失败时销毁定时器、清链表、释放已挂到 thread 的 sstate；目前漏 name/lockdep，不能称为完整逆操作 |

<a id="section-5"></a>

## 5. 创建内核线程与 root 线程

### 5.1 evl_run_kthread 系列宏

`_evl_run_kthread` 在调用者提供的容器中设置 threadfn、arg、status，初始化 done，构造 FIFO iattr，调用 evl_init_thread 和 __evl_run_kthread。它不替调用者分配容器。

`evl_run_kthread` 选 evl_oob_cpus；`evl_run_kthread_on_cpu` 使用指定 CPU 的单 CPU 掩码。两者共享其余协议。

### 5.2 __evl_run_kthread：父线程侧

父线程初始化 element，建立核心设备，调用 Linux kthread_run 启动 kthread_trampoline，将对象加入 namespace，然后等待 done。done 到达后 drain done_notify，若 status 为错误则返回该错误；成功时释放子线程 DORMANT，调用 evl_schedule。

element、device、spawn 的早期失败分别按标签回滚，最后 uninit_thread。启动后子线程的异常取消和对象拥有者清理不能等同于这些早期失败标签。

### 5.3 kthread_trampoline：子线程侧

先根据 EVL 初始类决定 Linux 对应策略：FIFO 归一化优先级后用 SCHED_FIFO，其余用 SCHED_NORMAL。再执行 map_kthread_self。映射成功后检查取消，运行真正 threadfn(arg)；函数返回或启动失败都进入 evl_cancel_thread(curr)，正常会通过自取消退出。

因此 threadfn 返回不是“内存可以直接释放”，它先转入取消与 Linux 退出协议。

### 5.4 map_kthread_self：启动握手的核心

pin CPU → 初始化 altsched/通知目标 → 绑定当前 task → 开启 Dovetail → 解除初始 DORMANT → 尝试切 oob。切换结果存入 status。

然后初始化并 post done_notify，登记全局线程链，再 hold DORMANT。正常成功时依靠同 CPU 的阶段顺序，inband 创建者不会早于该准备过程得到放行机会。创建者处理 done 并 drain 后再 release DORMANT，子线程才继续执行主体。

即使切 oob 发生异常，代码仍完成登记，并通过 status 让父线程不要按成功流程启动它；不能只根据收到 completion 就断言成功。

### 5.5 root 的特殊性

init_rq 先初始化 rq 锁、各调度类、rq 定时器和 curr，再用 ROOT/idle 属性调用 evl_init_thread，初始化 root 的 altsched，加入全局线程链。root 不被普通 count/killall 作为目标处理。

root 的意义是让调度器能在“EVL 业务线程”和“把 CPU 交还 Linux”之间统一选择；它不是用户或驱动拥有的普通可取消线程。

<a id="section-6"></a>

## 6. 开始运行：调度属性、阶段切换与控制入口

### 6.1 从基础属性到有效属性

`set_sched_attrs` 是 ABI 属性到调度核心的桥：取得 thread/rq 锁，调用 evl_find_sched_class 验证并转换参数，设置 RR 时间片，再调用 evl_set_thread_schedparam_locked，最后用带 check 的解锁路径处理等待队列重排。

`set_time_slice` 设置 rrperiod，非无限时间片要求大于用户 gravity 且基础类支持 yield；设置 RRB，并在目标当前运行时启动 rq->rrbtimer；取消 RR 时清标志、停止相应定时器。当前先写 rrperiod 再检查错误，失败原子性仍待核对。

`evl_set_thread_schedparam_locked` 调用策略层设置参数，比较旧/新 wprio。如果线程正在等待且有效权重变了，置 WCHAN，要求离开当前锁组合后调整等待顺序，避免反向拿 wchan 锁。再置 SCHEDP；若目标是 inband 用户线程，请求 RETUSER 回调。

`evl_set_thread_schedparam` 是获取锁并调用上述核心的公开包装；不能假定所有调用者通过 ioctl。

`__evl_propagate_schedparam_change` 把 EVL 基础优先级映射到 Linux：weak/0 对应 SCHED_NORMAL，其余主要对应 FIFO，并约束最大优先级。它锁内取值并清 SCHEDP，放锁后调用 sched_setscheduler_nocheck。用户态 pthread 缓存不一定同步更新。

`evl_set_kthread_priority` 调用内核参数接口设置 FIFO 优先级，并 schedule。PI/PP 的专门提升算法在 mutex/调度核心，不由这些基础参数接口代替。

### 6.2 stage 切换实际在 sched/core.c

进入 oob：evl_switch_oob 检查已经 attach、没有待处理信号，更新共享状态，通过 Dovetail 离开 inband；resume_oob_task 检查 CPU 归属，解除 INBAND，调度；回到 oob 后完成切换收尾，再检查取消及切换期间新到的信号。

返回 inband：evl_switch_inband_details 登记唤醒，摘 runnable 状态、置 INBAND、清相关等待/踢出信息，经 Dovetail 交回执行，再传播调度参数、统计 isw、按模式发 HM，最后同步 sstate。它的必要顺序见复盘 §3.1。

线程可能因为普通 Linux 系统调用、异常、信号或主动请求切回 inband。这不是 detach，thread 和身份仍保留。

### 6.3 用户接口分派：三层函数不能混淆

| 函数 | 角色 |
|---|---|
| thread_ioctl | Linux file 入口，用 element_of 经过 file binding 找 evl_thread，再转 __thread_ioctl |
| thread_oob_ioctl | oob file 入口，同样解析对象，再转 __thread_oob_ioctl |
| evl_functl_thread | 已由 namespace 找到对象的入口，按实际 stage 分派，并转换 compat 指针 |
| __thread_ioctl | 检查 ZOMBIE，处理 inband 专属操作，给七个控制请求加身份检查，然后进入 common |
| __thread_oob_ioctl | 检查 ZOMBIE，处理切换、monitor SIGNAL、YIELD，然后进入 common |
| thread_common_ioctl | 复制参数、调用调度/模式/唤醒函数、复制结果，多数分支最后 schedule |

thread_fops 把 open/release 接到通用 factory，ioctl 接到上述函数，compat 使用通用指针转接；还注册 observable 的 read/write/poll 入口。evl_is_thread_file 只比较 f_op 是否是 thread_fops，是类型识别，不是可信身份认证。

### 6.4 每个控制请求的行为

| 请求 | 行为与限制 |
|---|---|
| SET_SCHEDPARAM | copy 属性，验证策略/优先级，修改基础调度；inband 要 EVL 身份 |
| GET_SCHEDPARAM | 返回基础类和 bprio；查询不增加 EVL 身份要求 |
| GET_STATE | 返回有效类/cprio 与统计，当前 state 字段有遗留错误 |
| SET_MODE / CLEAR_MODE | 通过 update_mode 修改 HM 模式，返回旧模式；inband 要 EVL 身份 |
| UNBLOCK | 解除当前等待并报告 BREAK；不是清所有强制挂起条件 |
| DEMOTE | 降 weak 并 kick，解除妨碍返回 inband 的 lazy 条件 |
| SUSPEND / RESUME | hold/release SUSP，不等于 attach/detach |
| SWITCH_OOB | 正常 oob 请求进入处理器时已完成阶段切换；只能针对自己确认成功 |
| SWITCH_INBAND | 只允许操作自己；inband 入口相当于确认，oob 入口主动切换 |
| DETACH_SELF | inband 下解除调用者绑定；实现操作 current，而非任意目标线程 |
| JOIN | inband completion 等待目标最终拆除，不能 join 自己 |
| SIGNAL | oob 路径读取 eventfun，向目标线程的 monitor 等待发送定向事件；不是 Linux 信号 |
| YIELD | oob 路径对当前线程 release(0) 并 schedule；不是修改传入 fd 所有者的优先级 |
| SUBSCRIBE / UNSUBSCRIBE | inband 下转交附属 observable；不存在则保留拒绝结果 |

`update_mode` 拒绝 MODE_MASK 外的位，HMOBS 要求 observable。设置诊断模式而未显式指定信号/observable 方式时默认补 HMSIG；清理时保持诊断开关和通知方式之间的一致关系。

### 6.5 查询函数具体读取什么

`__get_sched_attrs` 调用调度类 getparam，把内部参数转换成 ABI；FIFO 的 RRB 标志将策略表现为 RR，TP/quota 写各自 union 字段。它要求对象已按调度锁协议固定。

`get_sched_attrs` 获取 thread/rq 锁，取 bprio 和 base_class，返回基础属性。`evl_get_thread_state` 同样锁定，但取 cprio/sched_class，另填 CPU、状态及统计。

当前调用者的输出结构未整体初始化，选择性填写 union 后拷整个结构有问题，见复盘 R7。读者应同时记住“接口想返回什么”和“现版本实际写了什么”。

<a id="section-7"></a>

## 7. 正常运行中的事件：等待、时间到期、唤醒与挂起

### 7.1 一次带超时的资源等待

例如线程等一个 EVL 事件，资源层先持有 wchan 锁检查条件。若条件不满足，把 thread->wait_next 挂进等待队列，再调用 evl_sleep_on。thread.c 负责线程状态和定时器，资源层负责具体资源条件和队列节点。

```mermaid
sequenceDiagram
    participant T as 当前 EVL 线程
    participant W as 资源等待通道
    participant R as EVL 调度器
    participant P as 生产者或定时器
    T->>W: 检查条件，登记 wait_next
    W->>T: evl_sleep_on(timeout, wchan)
    T->>R: 设置 PEND/DELAY，移除 READY
    T->>R: schedule 让出执行
    P->>W: 资源可用或等待超时
    W->>T: evl_wakeup_thread(mask, reason)
    T->>R: 无其他阻塞条件时重新入队
    R->>T: 选中后恢复原调用栈
    T->>W: 清理等待登记，解释 info/重新检查条件
```

图表示一般协议，不表示 timeout_handler 必须先拿资源层锁。实际超时直接调用线程唤醒，等待队列的收尾由对应等待协议负责。

### 7.2 evl_sleep_on_locked：建立阻塞条件

前提是当前线程及 rq 锁已持有、硬中断关闭。函数先确认没有禁止抢占却尝试睡眠，保存旧 state/info，清本轮等待的旧原因。

如果已经 KICKED，不再建立新的等待，设置 BREAK，必要时摘 READY，让系统调用返回路径有机会切 inband。

正常路径区分：

| 参数组合 | 设置与用途 |
|---|---|
| wchan 非空，超时有限 | 准备 rtimer，置 DELAY，保存 wchan 并置 PEND |
| wchan 非空，无限等待 | 只建立资源等待 PEND |
| wchan 为空，超时有限 | 单纯延时，使用 rtimer/DELAY |
| wchan 为空，无限值 | 周期等待情形，准备 ptimer 归属并置 WAIT |

相对超时转换为绝对日期；已经到期的绝对日期直接报告 TIMEO，不必真正睡眠。真正阻塞时标记 rq 需要重调度，移除原 READY。

函数不执行 context switch，也不代替资源层维护 wait_next。`evl_sleep_on` 只是增加 oob 前提检查和 thread/rq 加解锁的包装。

### 7.3 evl_wakeup_thread_locked：解除等待条件

它只接受 DELAY/PEND/WAIT 类掩码。若目标确实有相应条件，清这些状态；解除 PEND 时连带解除 DELAY、停止 rtimer，并清 wchan 指针。只在真的解除等待时添加 info 原因，防止一次已经成功的等待被后来的 unblock 误标成中断。

若没有其他 BLOCK 条件，也没有 READY，便重新入队、置 READY、请求调度；唤醒其他 rq 的线程还增加 rwa。`evl_wakeup_thread` 负责外围加解锁。

`evl_unblock_thread(thread, reason)` 使用 WAIT_MASK，并补充 BREAK。`evl_unblock_kthread` 包装它后再 schedule。这里的 unblock 不解除 DORMANT、FREEZE 或 SUSP，所以不能当作“无论什么原因都让它运行”。

### 7.4 timeout_handler 与 periodic_handler

timeout_handler 从 rtimer 反查所属线程，以 DELAY|PEND 和 TIMEO 唤醒。periodic_handler 从 ptimer 反查线程，以 WAIT 和 TIMEO 唤醒。两者是在定时器/oob 执行上下文中运行的短回调，不调用 Linux sleep。

回调使线程有资格运行，不保证业务代码立即得到 CPU。是否立即切换还取决于调度出口、优先级、其他阻塞位和调度类预算。

### 7.5 evl_delay、evl_sleep_until、evl_sleep

- `evl_delay` 调用 sleep_on，随后 schedule；恢复后若 info 有 BREAK，读取停止定时器时的剩余时间，否则返回 0。返回类型是时间，不是 errno。
- `evl_sleep_until` 先用 evl_cannot_block 检查上下文，对 monotonic 时钟做绝对等待，把非零剩余时间转换成 EINTR。
- `evl_sleep` 用 monotonic 当前时间加相对 delay，再进入 sleep_until。

用户的 clock_sleep 在 clock.c 里另处理用户 timespec、重启和剩余时间；不能把这几个内核便利函数和用户 nanosleep ABI 完全等同。

### 7.6 周期任务：evl_set_period 与 evl_wait_period

set_period 要求已 attach。clock 为 NULL 或 period 为 EVL_INFINITE 时停止 ptimer；否则拒绝小于该时钟 kernel gravity 的周期，锁定线程，准备 ptimer。首日期为无限值时用当前时刻计算默认首个绝对到期点，再启动周期定时器。

wait_period 要求周期定时器正在运行，否则 EAGAIN。读所属时钟当前值，如果尚未到下一周期，就以 WAIT 状态睡眠并交给 evl_sleep_schedule 解释结果；信号/打断产生的 ERESTARTSYS、EINTR直接返回。随后取 overruns，有超期则可写入输出参数并返回 ETIMEDOUT，否则返回 0。

周期等待不是“每次工作完成再相对睡 period”。周期时间线独立推进，执行过长会产生 overruns。ptrace 恢复后 IGNOVR 用于处理调试打断时间线的情形，相关计数逻辑还在 timer 子系统。

### 7.7 时间查询

`evl_get_thread_period` 优先返回正在运行的 ptimer.interval，否则 RRB 时返回 rrperiod，否则 0。名字中的 period 可能指周期任务周期，也可能指 RR 时间片。

`evl_get_thread_timeout` 当前先检查 DELAY，没有则返回 0；然后选正在运行的 rtimer，或作为后备的 ptimer，比较到期日期与 monotonic 当前时间；已到期但仍被查询到时返回 1ns，避免与“没有超时”混淆。它不是一个对所有 WAIT/时钟域都统一解释的精确剩余时间 API，尤其纯 WAIT 不通过开头的 DELAY 检查。

### 7.8 hold/release 与资源睡眠的区别

`evl_hold_thread` 添加 DORMANT、FREEZE、SUSP 等强制保持条件。通常摘掉 READY；若已 KICKED 且新增 lazy SUSP，则可能维持/加入 runnable 队列，让线程先完成必须的 inband 切换。目标正在 rq 上运行时请求重调度；用户线程只在 inband 条件下运行时，可请求下一次 RETUSER 回调。

`evl_release_thread_locked` 清指定保持条件，若仍有其他阻塞则不运行；解除 FREEZE 时优先按组头重排，以恢复调试前的优先级秩序；一般情形入队尾。mask 为 0 且线程已 READY 时，起到队列轮转作用，YIELD 使用这个路径。`evl_release_thread` 是加锁包装。

**源码差异提醒：** 当前 locked 函数在某处分支用 `thread->info & EVL_T_READY`，而 READY 是 state 位、同数值在 info 中代表 WCHAN。上面的说明是整体操作意图，不能抹掉这处待审计代码；详见复盘 §7.8。

### 7.9 evl_get_thread_wchan 与释放通道锁

调用者已经持 thread->lock、硬中断关闭。它读取 wchan 并尝试拿其锁；如果拿不到，先持 element 引用，临时放 thread 锁，cpu_relax，再重拿 thread 锁、放临时引用并重试。成功返回时 wchan 锁仍持有，thread 锁也恢复。

这样避免一边“线程锁→等待通道锁”、另一边“等待通道锁→线程锁”的死锁。返回 NULL 表示不再等待。调用者通过 thread.h 的 evl_put_thread_wchan 解锁非空通道。重试循环不等于有明确常数时间上界，实时性分析还需考虑竞争者。

<a id="section-8"></a>

## 8. 非正常控制事件：kick、demote、取消与健康通知

### 8.1 evl_kick_thread：临时要求回到 Linux

若已经 KICKED 或已在 INBAND，函数直接结束。否则解除等待并带 BREAK。对 USER 线程可能发 mayday，强制远程正在执行的用户线程返回核心；有 lazy 条件时请求 RETUSER，以便先切 inband 后再次应用挂起。

若调度类预算阻止已 READY 线程运行，evl_force_thread 让其越过这类限制以完成必要切换；否则在 lazy 条件下保证它暂时进入 runnable 队列。最后置 KICKED、请求调度。

kick 的目标是到达阶段迁移点，不直接撤销 EVL 身份，也不等于永久降为 weak。mayday/ucall 是 Dovetail 原语，当前没有替换成普通通知记录。

### 8.2 evl_demote_thread：调整类别后再 kick

先在调度锁下把目标改为 weak/0，再通过带 check 的解锁路径处理等待顺序变化；解除 lazy 强制挂起条件，再 kick。

这里“永久降级”指策略已被改为 weak，直到以后另行设置策略，而不是永远禁止它再成为实时线程。与临时 kick 相比，它改变了基本调度竞争能力。

### 8.3 evl_cancel_thread 与 __evl_test_cancel

cancel 拒绝 root。取得调度锁后，ZOMBIE 直接返回；否则记录 CANCELD。尚处于 DORMANT|INBAND 的新线程先被释放 DORMANT，以便它能走到取消点。

若取消的是当前线程，调用 evl_test_cancel。该头文件包装检查 CANCELD 后进入 __evl_test_cancel；后者若处于 rq IRQ 上下文则暂不退出，否则必要时切 inband，调用 Linux do_exit(0)，正常不返回。

取消其他 USER 线程时，先 demote，再经通知发 SIGTERM；取消其他内核线程则 kick，等待它到达取消点。调用尾部 schedule。CANCELD 也可在系统调用/阶段切换处被检查，所以取消不只依赖用户态是否处理 SIGTERM。

内核循环可以用 evl_kthread_should_stop 观察取消位，自行收尾后返回；它只读标志，不代替 join 或清理。

### 8.4 evl_signal_thread、deliver_inband_signals、send_inband_signal

这三层对应可信侧记录、inband 消费和真正 Linux 信号调用。

1. evl_signal_thread 检查 USER 和信号号范围，trace；SIGDEBUG 更新 value；把 BIT(sig) 合并进固定记录并 post。
2. deliver_inband_signals 拿到事件副本，如果 cookie 为 NULL 就忽略未映射对象；遍历 bits，对 SIGDEBUG 传 value，对其他信号传 0。
3. send_inband_signal 对 SIGDEBUG 构造 kernel_siginfo，并编码诊断标记；其他信号使用 Linux send_sig。

固定记录的内存有界，但同类信号合并、SIGDEBUG 后值覆盖前值。不能期待它提供逐条可靠日志。记录和 task cookie 的生命周期必须分别证明；中继 BUSY 的跨 CPU 风险见复盘 R3。

### 8.5 evl_notify_thread：健康事件的两条出路

有 HMSIG 就调用 evl_signal_thread(SIGDEBUG, tag)。有 HMOBS 就向 observable 发布 tag 和 details；无法投递时进行限速日志提示。两个模式可以同时启用，不能假定只走一条。

这也说明线程 fd 的 observable 不是调度状态本身，而是线程对外报告事件的通道。日志失败路径仍可能在实时相关上下文执行，是未完全解耦的依赖。

<a id="section-9"></a>

## 9. Linux/Dovetail 事件：线程仍然是 Linux task

### 9.1 handle_inband_event 是总分派器

| Dovetail 事件 | thread.c 的处理 |
|---|---|
| TASK_SIGNAL | handle_sigwake_event |
| TASK_MIGRATION | handle_migration_event |
| TASK_PTSTOP | handle_ptstop_event |
| TASK_PTCONT | handle_ptcont_event |
| TASK_RETUSER | handle_retuser_event |
| TASK_EXIT | 清订阅；已 attach 则 put_current_thread |
| PROCESS_CLEANUP | handle_cleanup_event |

这些入口不经过七个控制 ioctl 的 evl_may_control 检查。将它们列出来，才能准确理解新权限策略保护了哪些路径。

### 9.2 信号与迁移

handle_sigwake_event 从 Linux task 找 EVL 扩展；不存在就返回。存在则解除 FREEZE、kick、schedule。解除 FREEZE 与 ptrace 的 STOP/TRAP 同步有关，不能只把它当普通唤醒。

handle_migration_event 在 SMP 下检查目标 EVL 线程。如果它处于非 INBAND 的阻塞条件，用户线程会被请求 RETUSER，然后 kick/schedule，使其先回 inband。它不立即用 dest_cpu 重写 rq；sched/core.c 的 check_cpu_affinity 在重新进入 oob 时完成同步。

后者会处理不受支持 CPU、扩展某些亲和性条件并迁移 rq。这仍受 Linux task 状态影响，是未来安全边界工作的部分，不能视为已经纯可信化。

### 9.3 异常入口、出口与 mayday

`note_trap` 根据 user_mode 打印用户 PC 或内核符号，并带线程名、PID、异常号。它只是报告，不修复异常。

`handle_oob_trap_entry` 先过滤 NMI 和没有 EVL 绑定的上下文；INFAULT 已设置时报告递归异常并返回。正常设置 INFAULT，若为 ptrace 断点则 freeze_siblings 并使用特殊诊断原因，否则按 debug/WOSS 配置打印。随后切 inband，让 Linux 处理异常；用户异常可把 PC 放进 details。

`handle_oob_trap_exit` 对非 NMI 恢复适当硬中断状态，清 INFAULT。仅对内核态异常尝试立即回 oob，以维持内核代码中的锁/阶段一致性；用户态异常可以依赖后续系统调用边界的惰性切换。打印是否恢复成功也受模式控制。

`handle_oob_mayday` 检查 USER，只在仍未 INBAND 时执行切换，过滤刚切回 Linux 后迟到的 mayday。

### 9.4 ptrace：为什么会影响兄弟线程

freeze_siblings 取得 oob_mm 锁，递增 ptrace_seq，跳过 0，把当前线程和需要同步的兄弟线程标上同一轮次，对尚未进入 ptrace 停止队列的兄弟 hold FREEZE，最后 schedule。

handle_ptstop_event 避免重复 PTSTOP→PTCONT 序列重复登记，把当前线程加入 ptrace_queue，并置 PTRACE 状态。handle_ptcont_event 不直接放行所有线程，而是请求返回用户态前的 RETUSER 回调。

handle_retuser_event 的正常非 ptrace 分支只是尝试回 oob；若因待处理信号得到 ERESTARTSYS，再请求下一次回调。

ptrace 分支清 PTRACE，尝试回 oob，从停止队列移除本线程，记录队列是否已经空和当前轮次，并置 IGNOVR。最后一个返回者 thaw_siblings，flush ptrace_wait 并 schedule；其余返回者在 ptrace_wait 上等待 ptrace_release 条件。如果切换因信号失败，避免错误进入等待或执行 oob 返回尾部。

ptrace_release 在 mm 锁下判断“队列为空，或等待者的轮次已经不匹配”。thaw_siblings 遍历同 mm 的其他 EVL 线程，release FREEZE，然后 schedule。

所以调试当前线程会改变同 mm 其他线程的运行状态。这套行为是保持调试时 EVL 优先级和同步语义的设计，不是单纯读取一个无关显示位。

### 9.5 返回用户态的共同尾部

handle_retuser_event 完成条件允许的 oob 恢复后调用 evl_exit_to_user。系统调用出口也使用它处理 pending kick、弱类回 inband 等条件。它位于关联调度/系统调用代码，解释了为什么 thread.c 的一些函数只置位、不立即完成整个动作。

<a id="section-10"></a>

## 10. 运行时观测：线程 fd、sysfs 和统计

### 10.1 线程 fd 的 read/write/poll 是 observable 转接

| 函数 | 实际处理 |
|---|---|
| thread_read | 解析线程，要求 observable，按 O_NONBLOCK 选择是否等待，调用 evl_read_observable |
| thread_oob_read | 同样取 observable，但从 oob file 路径进入；仍读取 filp->f_flags |
| thread_write | 要求 observable，调用 evl_write_observable |
| thread_oob_write | oob 版本的相同转接 |
| thread_poll | 把 filp 和 Linux poll_table 传给 evl_poll_observable |
| thread_oob_poll | 把 oob_poll_wait 传给 evl_oob_poll_observable |

没有 observable 时读写返回 EPERM，poll 返回 POLLERR。读线程 fd 不是读线程寄存器或栈；写它也不是给任意 thread 状态字段赋值。

### 10.2 三个 sysfs 快照函数

evl_thread_gate_sched 在 thread 锁内复制优先级、CPU、类名，并调用类的 sched_show 写局部 class_info；解锁后复制给 out。它只获取 thread 锁，不应把该快照夸大成同时锁住整个 rq 的所有统计和调度对象。

evl_thread_gate_wchan 在 thread 锁内读取 wchan 并复制名字，解锁后写到调用者缓冲区。当前调用方传入固定非零长度；这个普通 C 函数本身不是能任意接受恶意长度的独立安全门。

evl_thread_gate_stats 在 thread 锁内读取 rq 的账本时间、计算区间差值、更新 lastperiod、采集四个计数；放锁后写 out。它得到的是当前实现定义的统计采样，不保证所有并发统计更新都形成全系统原子快照。

### 10.3 七个 show 逐个看

| 函数 | 内容与操作顺序 |
|---|---|
| state_show | 取得 element 引用，READ_ONCE(state)，格式化，放引用；它不像其他简单属性那样都先 put 再格式化 |
| sched_show | 取引用、调用 sched 门、put，再输出 cpu/bprio/cprio/类名和附加信息 |
| stats_show：RUNSTATS 开 | 取快照并 put；缩放统计区间以做除法，计算使用率，再输出计数和时间 |
| stats_show：RUNSTATS 关 | 固定输出六个 0，不采集运行账本 |
| timeout_show | 调 evl_get_thread_timeout 取值，put 后格式化 |
| pid_show | 调 evl_get_inband_pid 取值，put 后格式化 |
| observable_show | 读 element 是否可观察，put 后格式化 |
| wchan_show | 先检查 factory 访问权限，再取快照、put、格式化通道名 |

evl_get_inband_pid 对 ROOT/DORMANT/ZOMBIE 返回 0，task 指针异常为空返回 -1，否则调用 task_pid_nr。这是显示辅助，不应用来建立可信身份。

thread_attrs 列出七个属性；ATTRIBUTE_GROUPS 构造属性组；evl_thread_factory 把这些属性、thread_fops、build/dispose、最大设备数和 CLONE 标记交给通用 factory 注册。

### 10.4 为什么 sysfs 引用不代表一切成员都可长期使用

evl_get_element_by_dev 从 drvdata 取得对象并持引用。uninit_thread 会先隐藏 drvdata，使后来的读取失败；但已经进入的操作仍需要各自的同步和资源生命周期保证。不能仅凭“先 hide 再 free”就宣称所有并发读取都已获得证明。历史读取测试没有报警是运行证据，不是覆盖所有时序的证明。

<a id="section-11"></a>

## 11. 退出与销毁：沿三条来源汇合

### 11.1 三个入口

```mermaid
flowchart TD
    D[主动 detach ioctl] --> P[put_current_thread]
    E[Linux TASK_EXIT] --> S[清订阅]
    S --> P
    X[exec 或 mm cleanup] --> C[handle_cleanup_event]
    C -->|仍绑定且非 PF_EXITING| P
    P --> U[cleanup_current_thread]
    U --> Z[解绑并进入 ZOMBIE，拆调度资源]
    P --> R[释放运行生命周期引用]
    R --> W[等待其他引用结束]
    W --> F[通用 factory 最后 put]
    F --> Q[thread_factory_dispose]
    Q --> M[USER 经 RCU 释放；kthread 由拥有者回收]
```

图中的普通出口和“构建成功但设备发布失败”的 dispose 分支不同，后者见 §11.6。通知 drain 的准确位置也必须看 §11.7，不能只按图推断安全顺序。

### 11.2 evl_detach_self 与 Linux exit

evl_detach_self 检查当前确实绑定 EVL，再调用 put_current_thread。它解除 EVL 扩展，但不终止 Linux task。用户库之后关闭自身 fd、清 TLS。

TASK_EXIT 分支先 evl_drop_subscriptions(evl_get_subscriber())，再在存在 evl_current 时 put_current_thread。没有 attach 的任务也可能有订阅，因此清订阅不能只放在“有 EVL thread”分支中。

cancel 自身会经 do_exit 进入 Linux 退出事件；cancel 别人则是发请求并推动对方走到这里，不是在发起者的调用栈直接 kfree 目标。

### 11.3 handle_cleanup_event：exec 与 mm 的关系

如果当前还有 EVL 绑定，且 Linux task 没有 PF_EXITING，说明可能是 exec 替换地址空间，它模拟一次解除绑定，因为旧 EVL 绑定不应跨 exec 保留。若退出路径已经清理过，curr 为 NULL，就不重复拆线程。

之后对传入 mm 的 oob_state 调用 evl_flush_oob_mm，释放进程级 EVL 状态。线程清理和 mm 清理是两个层次，不能只做其一。

### 11.4 cleanup_current_thread：停止关联，再清内部状态

该函数运行在 inband。保存当前 Dovetail state 和 EVL 对象，trace unmap，停止 alternate scheduling，drop_owned_elements，调用 do_cleanup_current，最后把 per-task 的 thread 指针清 NULL。

drop_owned_elements 遍历当前 oob_mm 的 elements，把每个 process-owned element 从 owned 链移除并放初始引用。当前代码是在每次这条线程清理路径上检查并处理该列表，不能凭“process-owned”一词改写成只在最后一个线程退出时才发生。若其他操作仍持引用，真正 disposal 继续推迟。

put_current_thread 在上述清理结束后，再 evl_put_element，匹配用户线程构建时额外取得的运行引用。它是“拆绑定”和“放运行引用”的组合，不是通用 free。

### 11.5 do_cleanup_current 与 uninit_thread：资源拆除的两层

do_cleanup_current 先 flush observable 的订阅者，再丢弃当前线程的 mutex 所有权，因为释放锁可能改变 PI/PP 和 rq 状态。

USER 分支释放共享堆 sstate、设为 NULL，清 poll 表，prepare_creds 后撤销本次提升的 capabilities，提交新凭据。随后 dequeue_old_thread，移除 namespace，取得调度锁，若 READY 则出队，设置 ZOMBIE，解锁，再 uninit_thread。

dequeue_old_thread 在全局链表锁下删除 next、减少 evl_nrthreads；有 oob_mm 时再删除 mm_next。它改变的是注册/存活列表，不负责 rq_next 的调度出队。

uninit_thread 先 hide element，阻止新的 sysfs 解析；销毁 rtimer/ptimer；在调度锁下 evl_forget_thread，释放调度类关联；非 root 注销 lockdep key；最后 kfree(name)。它不释放 evl_thread 容器，也不保证最后 element 引用已经消失。

这就是“ZOMBIE 对象仍可被文件引用，但名字和调度资源已经不存在”的根源。当前 ioctl 先检查 ZOMBIE 返回 ESTALE，但其他直接内核调用仍要遵守对象状态约定。

可以把资源获得和释放配对来看：

| 资源/关系 | 获得或建立 | 正常解除 | 失败路径与注意事项 |
|---|---|---|---|
| evl_thread 容器 | 用户 kzalloc；内核由调用者提供 | USER 的 dispose 安排 RCU 回收；内核调用者回收 | 不能对 kthread 统一 kfree(thread) |
| name | evl_init_thread 的 kvasprintf | uninit_thread | init 内部失败会释放；map 失败回滚当前遗漏 |
| lockdep key | evl_init_thread 成功路径注册 | 非 root 的 uninit_thread | map 失败路径当前没有完整配对 |
| rtimer/ptimer | evl_init_thread | uninit_thread | init 内部失败与 discard 也会销毁 |
| sstate | map_uthread_self | USER 清理中的 evl_free_chunk | prepare_creds 失败前尚未挂到 thread，当前会遗漏 |
| 临时提升的 capability | add_u_cap + commit_creds | USER 清理时 drop_u_cap + commit_creds | prepare_creds 在清理时也可能失败，当前仅在成功获得新 cred 时撤销 |
| task→thread 绑定 | set_oob_threadinfo | cleanup_current_thread 清 NULL | 设备发布失败的非 ZOMBIE dispose 也需清绑定 |
| 全局/mm 链 | enqueue_new_thread | dequeue_old_thread | 全局注册与 rq 调度入队分别管理 |
| namespace 身份 | thread_factory_build 或父侧启动 | do_cleanup_current 移除 | 身份撤销与最后引用不是同一时点 |
| 运行生命周期引用 | 用户构建中的 evl_get_element | put_current_thread | 使最后 fd 关闭不直接销毁活用户线程 |
| observable | 构建时可选创建 | cleanup 先 flush，dispose 再 put | flush 是通知/清队列，不等于释放对象引用 |
| 通知在途使用 | post、take | done、drain 协议 | 不等价于普通 element 引用；存在复盘 R2/R3 |
| element 名字/设备 | 通用 factory 初始化/发布 | 通用最后 put 移设备，dispose 调 destroy_element | 与 thread->name、线程调度资源分别回收 |

这张表解释了为什么一个统一的 free 函数不足以覆盖所有失败点：每条路径已获得的资源集合不同，且有些关系已经对其他 CPU 可见。

### 11.6 thread_factory_dispose：最后引用与发布失败

普通 ZOMBIE 情况：放 observable 引用，销毁 element 的剩余资源，完成 exited，必要时唤醒 join_all，随后 drain 两条线程通知，USER 对象安排 kfree_rcu。

非 ZOMBIE 情况：按注释是线程构造成功而设备发布失败，要求目标就是当前线程；放 observable，cleanup_current_thread，销毁 element，然后进入共同 drain/回收尾部。这不是随时都能用于任意活线程的“强制删除”入口。

外层最后 put 在 factory.c 中可能同步执行，也可能通过一次性 put_call 通知和 flusher 延后执行。RCU 是内存回收延迟，不保证此前任意异步 cookie 都已停止使用；这些仍要靠自己的协议。

### 11.7 当前顺序与应有契约的差别

现代码的顺序是：

```text
complete_all(exited)
wake join_all（有等待者时）
drain(inband_wakeup)
drain(inband_signals)
USER: kfree_rcu
```

因此 join 可能在 drain 之前返回。内核对象拥有者随后释放外壳，清理者仍可能访问嵌入记录；这是复盘 R2，不是导读遗漏的额外保护。

阅读设计时应记住期望契约：“宣布完全退出后，调用者可以回收允许其拥有的存储。”当前实现还需要调整，本文不把期望顺序冒充成已有代码。

### 11.8 evl_join_thread 与内核包装

join 拒绝 root，自己 join 自己返回 EDEADLK。若调用者是正在 oob 的 EVL 线程，先释放调度锁、切 inband，再等待目标 exited completion；成功等待后，若之前切过来，再尝试切回 oob。

可中断等待收到信号时返回 EINTR，不重启；此分支直接返回，不执行末尾切回 oob。不可中断模式用于 evl_stop_kthread 等内部回收路径。

它等的是 disposal，不只是 ZOMBIE。额外 fd/引用可能推迟 completion，因此等待者与其持有的引用关系必须仔细设计。

当前还有 `thread->info & EVL_T_DORMANT` 检查，而 DORMANT 属于 state；这处保留为复盘 §7.8 的待审计问题，不按注释擅自解释成正确的 dormant 快速返回。

`evl_stop_kthread` 依次 cancel、不可中断 join；`evl_join_kthread` 只包装 join；两者都不替调用者 free 容器。`evl_current_kthread` 从当前非 USER 的 EVL 对象做 container_of，调用者须处于真实内核线程上下文，不能把 root 占位对象当成带完整外壳的业务 kthread。

### 11.9 evl_count_threads 与 evl_killall

count 在 thread_list_lock 下遍历，跳过 ROOT，只数 state 包含 mask 所有位的对象。mask=USER 数用户线程。它是瞬时列表观察，不包含尚未 enqueue 的创建请求。

killall 只允许非 EVL 的 inband 调用者，拒绝 evl_current 非空。它在链表锁下记总数、筛目标、取引用并挂入临时 kill_list，放锁后打印、取消并 put。随后等待 evl_nrthreads 等于原总数减目标数，允许信号中断并返回 EINTR。

这里至少有三类约束：临时链表和目标生命周期、锁外 name 有效性、创建/退出并发下的计数等待条件。当前 name 问题与 stop/clone 窗口见复盘 R1/R4。count+killall 不能自动组合成一个原子的停机操作。

<a id="section-12"></a>

## 12. thread.h 的小函数和宏：容易被漏读的部分

| 接口 | 精确用途 |
|---|---|
| evl_current | 从当前 task 的 Dovetail 状态取 evl_thread |
| evl_thread_from_task | 从指定 Linux task 查绑定，信号/迁移回调使用 |
| evl_thread_rq / evl_current_rq | 读取对象归属 rq；不替调用者稳定迁移或加锁 |
| evl_may_control | 当前 task 是否已 attach；不检查 stage、uid 或是否同进程 |
| evl_sync_sstate | 有 sstate 时发布当前 state/info，不复制 pp_pending |
| evl_clear_sync_sstate | 只在发布副本上清给定位，再同步 info；不修改内核 state |
| evl_set_sync_sstate | 只在发布副本上置给定位，再同步 info；用于阶段切换提前/补偿发布 |
| evl_double_thread_lock | 硬中断已关时按地址顺序锁两个不同线程，避免 ABBA |
| evl_test_cancel | 有当前线程且 CANCELD 时调用 __evl_test_cancel |
| evl_propagate_schedparam_change | 只有 SCHEDP 时调用真正的 Linux 参数传播 |
| evl_get_subscriber / evl_set_subscriber | 读写 per-task 的 observable 订阅上下文，独立于是否已 attach |
| _evl_run_kthread / evl_run_kthread / evl_run_kthread_on_cpu | 构造初始属性、初始化外壳并执行启动协议，见第 5 节 |
| evl_stop_kthread | cancel + 不可中断 join |
| evl_kthread_should_stop | 读当前线程 CANCELD，要求有效 EVL 上下文 |
| evl_join_kthread | 对内嵌 thread 调 join |
| evl_current_kthread | 在适用上下文中取内核线程外壳；USER/无绑定返回 NULL |
| evl_put_thread_wchan | 断言通道锁已持有并释放，与 get 配对 |

头文件还有 evl_discard_thread 的声明，但本次在 include 与 kernel/evl 中未找到其实现或调用；它不是本文正常生命周期中的实际清理步骤。不能因为名字适合就把它填进调用图。

外部常用宏 evl_get_thread_rq、evl_put_thread_rq、evl_put_thread_rq_check 在 sched.h 中；check 版本保存待重排条件、暂持引用、释放锁后调整等待优先级，再放引用。看到函数尾部的 check，意味着它还有等待队列这一层收尾。

<a id="section-13"></a>

## 13. 用一个完整实例串联前面的函数

假设一个已经创建的 pthread 需要周期采样，偶尔等待事件，并在最后主动 detach：

1. 用户库初始化并锁定内存，clone 一个 thread element。thread_factory_build 创建可观察对象（如果请求），evl_init_thread 建立锁、定时器和初始 weak 状态。
2. map_uthread_self 分配 sstate、提升并记录能力、绑定 task/mm、登记线程。factory 发布设备和 fd；libevl 保存 TLS 并设置实际调度属性。
3. oob 系统调用经 Dovetail 进入 EVL。resume_oob_task 解除 INBAND，调度器在适当时机选中该线程；此时 Linux task 仍存在。
4. 若采用内核周期接口，set_period 建立 ptimer 时间线；每轮 wait_period 睡眠，periodic_handler 到期解除 WAIT。用户态 clock_sleep 使用对应 clock 路径，并非必然直接调用 set_period。
5. 需要资源时，资源层登记 wait_next，sleep_on 设置 PEND/DELAY，调度出去。生产者唤醒或 timeout_handler 到期后，线程恢复并检查 info，不能只根据“被唤醒”推断资源成功到达。
6. 另一个可信 EVL 线程调整它的优先级，set_sched_attrs 更新基础属性；若正在资源队列中等待，WCHAN 触发安全的重排。随后适当的 inband 时机传播 Linux 参数。
7. 若收到 Linux 信号，handle_sigwake_event kick 它，系统调用出口推动切 inband；健康监视可记录 SIGDEBUG/observable。信号处理结束后按正常路径再次进入 oob。
8. 如果发生调试断点，freeze_siblings 等协议可能冻结同 mm 兄弟线程；调试恢复后 RETUSER 协调所有参与者，并处理周期时间线的不连续。
9. 主动 detach 时 put_current_thread 清绑定、释放持锁/共享状态/定时器等，进入 ZOMBIE，放运行引用。Linux pthread 仍继续执行；用户库关闭 fd、清 TLS。
10. 最后引用消失时 factory 调 dispose，完成剩余资源回收和通知清理，USER 内存通过 RCU 延后释放。当前退出完成与 drain 的顺序问题仍需修复。

若第 9 步换成线程函数返回触发 Linux exit，入口改为 TASK_EXIT；若换成 exec，则由 PROCESS_CLEANUP 拆旧绑定；若是内核线程，最后容器释放由驱动负责。三种情况共享很多内部函数，但对象所有者和完成契约不同。

<a id="section-14"></a>

## 14. 按源码顺序的完整函数索引

下面行号固定于文首提交。索引覆盖 thread.c 的所有函数定义；stats_show 有两个编译分支，所以共 102 个定义、101 个不同名字。每项“阅读位置”指本篇中具体解释该函数的章节。

| 函数 | 源码行 | 阅读位置 | 生命周期职责 |
|---|---:|---|---|
| [timeout_handler](../../linux-evl/kernel/evl/thread.c#L58) | 58 | [§7.4](#section-7) | 定时器到期 |
| [periodic_handler](../../linux-evl/kernel/evl/thread.c#L65) | 65 | [§7.4](#section-7) | 定时器到期 |
| [enqueue_new_thread](../../linux-evl/kernel/evl/thread.c#L73) | 73 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [dequeue_old_thread](../../linux-evl/kernel/evl/thread.c#L90) | 90 | [§11.5](#section-11) | 内部资源与注册拆除 |
| [set_oob_threadinfo](../../linux-evl/kernel/evl/thread.c#L109) | 109 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [set_oob_mminfo](../../linux-evl/kernel/evl/thread.c#L117) | 117 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [add_u_cap](../../linux-evl/kernel/evl/thread.c#L122) | 122 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [drop_u_cap](../../linux-evl/kernel/evl/thread.c#L132) | 132 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [pin_to_initial_cpu](../../linux-evl/kernel/evl/thread.c#L142) | 142 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [set_inband_notify_target](../../linux-evl/kernel/evl/thread.c#L184) | 184 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [evl_init_thread](../../linux-evl/kernel/evl/thread.c#L190) | 190 | [§4.3](#section-4) | 调度对象初始化 |
| [uninit_thread](../../linux-evl/kernel/evl/thread.c#L310) | 310 | [§11.5](#section-11) | 内部资源与注册拆除 |
| [do_cleanup_current](../../linux-evl/kernel/evl/thread.c#L336) | 336 | [§11.5](#section-11) | 内部资源与注册拆除 |
| [drop_owned_elements](../../linux-evl/kernel/evl/thread.c#L383) | 383 | [§11.4](#section-11) | 绑定清理及运行引用 |
| [cleanup_current_thread](../../linux-evl/kernel/evl/thread.c#L412) | 412 | [§11.4](#section-11) | 绑定清理及运行引用 |
| [put_current_thread](../../linux-evl/kernel/evl/thread.c#L429) | 429 | [§11.4](#section-11) | 绑定清理及运行引用 |
| [map_kthread_self](../../linux-evl/kernel/evl/thread.c#L437) | 437 | [§5.4](#section-5) | 内核线程绑定与启动握手 |
| [kthread_trampoline](../../linux-evl/kernel/evl/thread.c#L476) | 476 | [§5.3](#section-5) | 内核线程执行入口 |
| [__evl_run_kthread](../../linux-evl/kernel/evl/thread.c#L516) | 516 | [§5.2](#section-5) | 内核线程父侧启动 |
| [evl_sleep_on_locked](../../linux-evl/kernel/evl/thread.c#L562) | 562 | [§7.2](#section-7) | 建立等待状态 |
| [evl_sleep_on](../../linux-evl/kernel/evl/thread.c#L628) | 628 | [§7.2](#section-7) | 建立等待状态 |
| [evl_wakeup_thread_locked](../../linux-evl/kernel/evl/thread.c#L644) | 644 | [§7.3](#section-7) | 解除资源等待 |
| [evl_wakeup_thread](../../linux-evl/kernel/evl/thread.c#L692) | 692 | [§7.3](#section-7) | 解除资源等待 |
| [evl_hold_thread](../../linux-evl/kernel/evl/thread.c#L702) | 702 | [§7.8](#section-7) | 强制保持与恢复 |
| [evl_release_thread_locked](../../linux-evl/kernel/evl/thread.c#L763) | 763 | [§7.8](#section-7) | 强制保持与恢复 |
| [evl_release_thread](../../linux-evl/kernel/evl/thread.c#L813) | 813 | [§7.8](#section-7) | 强制保持与恢复 |
| [evl_set_kthread_priority](../../linux-evl/kernel/evl/thread.c#L823) | 823 | [§6.1](#section-6) | 调度属性设置及传播 |
| [evl_unblock_kthread](../../linux-evl/kernel/evl/thread.c#L832) | 832 | [§7.3](#section-7) | 解除资源等待 |
| [evl_get_thread_timeout](../../linux-evl/kernel/evl/thread.c#L840) | 840 | [§7.7](#section-7) | 时间查询 |
| [evl_get_thread_period](../../linux-evl/kernel/evl/thread.c#L864) | 864 | [§7.7](#section-7) | 时间查询 |
| [evl_delay](../../linux-evl/kernel/evl/thread.c#L882) | 882 | [§7.5](#section-7) | 单次延时 |
| [evl_sleep_until](../../linux-evl/kernel/evl/thread.c#L898) | 898 | [§7.5](#section-7) | 单次延时 |
| [evl_sleep](../../linux-evl/kernel/evl/thread.c#L911) | 911 | [§7.5](#section-7) | 单次延时 |
| [evl_set_period](../../linux-evl/kernel/evl/thread.c#L918) | 918 | [§7.6](#section-7) | 周期时间线 |
| [evl_wait_period](../../linux-evl/kernel/evl/thread.c#L955) | 955 | [§7.6](#section-7) | 周期时间线 |
| [evl_cancel_thread](../../linux-evl/kernel/evl/thread.c#L990) | 990 | [§8.3](#section-8) | 取消与自退出 |
| [evl_detach_self](../../linux-evl/kernel/evl/thread.c#L1058) | 1058 | [§11.2](#section-11) | 主动解除绑定 |
| [evl_join_thread](../../linux-evl/kernel/evl/thread.c#L1068) | 1068 | [§11.8](#section-11) | 等待销毁完成 |
| [evl_set_thread_schedparam](../../linux-evl/kernel/evl/thread.c#L1124) | 1124 | [§6.1](#section-6) | 调度属性设置及传播 |
| [evl_set_thread_schedparam_locked](../../linux-evl/kernel/evl/thread.c#L1148) | 1148 | [§6.1](#section-6) | 调度属性设置及传播 |
| [__evl_test_cancel](../../linux-evl/kernel/evl/thread.c#L1187) | 1187 | [§8.3](#section-8) | 取消与自退出 |
| [__evl_propagate_schedparam_change](../../linux-evl/kernel/evl/thread.c#L1208) | 1208 | [§6.1](#section-6) | 调度属性设置及传播 |
| [evl_unblock_thread](../../linux-evl/kernel/evl/thread.c#L1258) | 1258 | [§7.3](#section-7) | 解除资源等待 |
| [evl_kick_thread](../../linux-evl/kernel/evl/thread.c#L1295) | 1295 | [§8.1](#section-8) | 临时阶段降级请求 |
| [evl_demote_thread](../../linux-evl/kernel/evl/thread.c#L1373) | 1373 | [§8.2](#section-8) | 改为弱类并降级 |
| [send_inband_signal](../../linux-evl/kernel/evl/thread.c#L1407) | 1407 | [§8.4](#section-8) | 固定记录到 Linux 信号 |
| [deliver_inband_signals](../../linux-evl/kernel/evl/thread.c#L1427) | 1427 | [§8.4](#section-8) | 固定记录到 Linux 信号 |
| [evl_signal_thread](../../linux-evl/kernel/evl/thread.c#L1447) | 1447 | [§8.4](#section-8) | 固定记录到 Linux 信号 |
| [evl_notify_thread](../../linux-evl/kernel/evl/thread.c#L1464) | 1464 | [§8.5](#section-8) | 健康事件发布 |
| [evl_count_threads](../../linux-evl/kernel/evl/thread.c#L1485) | 1485 | [§11.9](#section-11) | 线程计数与批量取消 |
| [evl_killall](../../linux-evl/kernel/evl/thread.c#L1504) | 1504 | [§11.9](#section-11) | 线程计数与批量取消 |
| [evl_get_thread_wchan](../../linux-evl/kernel/evl/thread.c#L1565) | 1565 | [§7.9](#section-7) | 等待通道锁协议 |
| [evl_get_inband_pid](../../linux-evl/kernel/evl/thread.c#L1606) | 1606 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [arch_inband_task_init](../../linux-evl/kernel/evl/thread.c#L1617) | 1617 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [freeze_siblings](../../linux-evl/kernel/evl/thread.c#L1624) | 1624 | [§9.4](#section-9) | ptrace 同进程同步 |
| [thaw_siblings](../../linux-evl/kernel/evl/thread.c#L1658) | 1658 | [§9.4](#section-9) | ptrace 同进程同步 |
| [note_trap](../../linux-evl/kernel/evl/thread.c#L1676) | 1676 | [§9.3](#section-9) | 异常和强制返回 |
| [handle_oob_trap_entry](../../linux-evl/kernel/evl/thread.c#L1697) | 1697 | [§9.3](#section-9) | 异常和强制返回 |
| [handle_oob_trap_exit](../../linux-evl/kernel/evl/thread.c#L1749) | 1749 | [§9.3](#section-9) | 异常和强制返回 |
| [handle_oob_mayday](../../linux-evl/kernel/evl/thread.c#L1786) | 1786 | [§9.3](#section-9) | 异常和强制返回 |
| [handle_migration_event](../../linux-evl/kernel/evl/thread.c#L1802) | 1802 | [§9.2](#section-9) | Linux 信号与迁移 |
| [handle_sigwake_event](../../linux-evl/kernel/evl/thread.c#L1836) | 1836 | [§9.2](#section-9) | Linux 信号与迁移 |
| [handle_ptstop_event](../../linux-evl/kernel/evl/thread.c#L1859) | 1859 | [§9.4](#section-9) | ptrace 同进程同步 |
| [handle_ptcont_event](../../linux-evl/kernel/evl/thread.c#L1893) | 1893 | [§9.4](#section-9) | ptrace 同进程同步 |
| [ptrace_release](../../linux-evl/kernel/evl/thread.c#L1903) | 1903 | [§9.4](#section-9) | ptrace 同进程同步 |
| [handle_retuser_event](../../linux-evl/kernel/evl/thread.c#L1916) | 1916 | [§9.4](#section-9) | ptrace 同进程同步 |
| [handle_cleanup_event](../../linux-evl/kernel/evl/thread.c#L1988) | 1988 | [§11.3](#section-11) | exec/mm 清理 |
| [handle_inband_event](../../linux-evl/kernel/evl/thread.c#L2013) | 2013 | [§9.1](#section-9) | Dovetail 事件分派 |
| [set_time_slice](../../linux-evl/kernel/evl/thread.c#L2045) | 2045 | [§6.1](#section-6) | 调度属性设置及传播 |
| [set_sched_attrs](../../linux-evl/kernel/evl/thread.c#L2074) | 2074 | [§6.1](#section-6) | 调度属性设置及传播 |
| [__get_sched_attrs](../../linux-evl/kernel/evl/thread.c#L2108) | 2108 | [§6.5](#section-6) | 基础和有效调度属性查询 |
| [get_sched_attrs](../../linux-evl/kernel/evl/thread.c#L2147) | 2147 | [§6.5](#section-6) | 基础和有效调度属性查询 |
| [evl_get_thread_state](../../linux-evl/kernel/evl/thread.c#L2160) | 2160 | [§6.5](#section-6) | 基础和有效调度属性查询 |
| [update_mode](../../linux-evl/kernel/evl/thread.c#L2182) | 2182 | [§6.4](#section-6) | 健康模式设置 |
| [thread_common_ioctl](../../linux-evl/kernel/evl/thread.c#L2223) | 2223 | [§6.3](#section-6) | 对象入口与请求分派 |
| [__thread_oob_ioctl](../../linux-evl/kernel/evl/thread.c#L2287) | 2287 | [§6.3](#section-6) | 对象入口与请求分派 |
| [thread_oob_ioctl](../../linux-evl/kernel/evl/thread.c#L2326) | 2326 | [§6.3](#section-6) | 对象入口与请求分派 |
| [__thread_ioctl](../../linux-evl/kernel/evl/thread.c#L2334) | 2334 | [§6.3](#section-6) | 对象入口与请求分派 |
| [thread_ioctl](../../linux-evl/kernel/evl/thread.c#L2381) | 2381 | [§6.3](#section-6) | 对象入口与请求分派 |
| [thread_oob_read](../../linux-evl/kernel/evl/thread.c#L2389) | 2389 | [§10.1](#section-10) | observable 文件转接 |
| [thread_oob_write](../../linux-evl/kernel/evl/thread.c#L2401) | 2401 | [§10.1](#section-10) | observable 文件转接 |
| [thread_oob_poll](../../linux-evl/kernel/evl/thread.c#L2412) | 2412 | [§10.1](#section-10) | observable 文件转接 |
| [thread_write](../../linux-evl/kernel/evl/thread.c#L2423) | 2423 | [§10.1](#section-10) | observable 文件转接 |
| [thread_read](../../linux-evl/kernel/evl/thread.c#L2434) | 2434 | [§10.1](#section-10) | observable 文件转接 |
| [thread_poll](../../linux-evl/kernel/evl/thread.c#L2446) | 2446 | [§10.1](#section-10) | observable 文件转接 |
| [evl_is_thread_file](../../linux-evl/kernel/evl/thread.c#L2456) | 2456 | [§6.3](#section-6) | 对象入口与请求分派 |
| [evl_functl_thread](../../linux-evl/kernel/evl/thread.c#L2479) | 2479 | [§6.3](#section-6) | 对象入口与请求分派 |
| [map_uthread_self](../../linux-evl/kernel/evl/thread.c#L2490) | 2490 | [§4.4](#section-4) | 用户 task 绑定 |
| [discard_unmapped_uthread](../../linux-evl/kernel/evl/thread.c#L2557) | 2557 | [§4.5](#section-4) | 映射辅助与失败回滚 |
| [thread_factory_build](../../linux-evl/kernel/evl/thread.c#L2569) | 2569 | [§4.2](#section-4) | 创建流程组织 |
| [thread_factory_dispose](../../linux-evl/kernel/evl/thread.c#L2683) | 2683 | [§11.6](#section-11) | 最终销毁或发布失败回滚 |
| [evl_thread_gate_sched](../../linux-evl/kernel/evl/thread.c#L2745) | 2745 | [§10.2](#section-10) | sysfs 快照采集 |
| [evl_thread_gate_wchan](../../linux-evl/kernel/evl/thread.c#L2777) | 2777 | [§10.2](#section-10) | sysfs 快照采集 |
| [evl_thread_gate_stats](../../linux-evl/kernel/evl/thread.c#L2808) | 2808 | [§10.2](#section-10) | sysfs 快照采集 |
| [state_show](../../linux-evl/kernel/evl/thread.c#L2848) | 2848 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [sched_show](../../linux-evl/kernel/evl/thread.c#L2868) | 2868 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [stats_show（RUNSTATS 开）](../../linux-evl/kernel/evl/thread.c#L2897) | 2897 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [stats_show（RUNSTATS 关）](../../linux-evl/kernel/evl/thread.c#L2935) | 2935 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [timeout_show](../../linux-evl/kernel/evl/thread.c#L2946) | 2946 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [pid_show](../../linux-evl/kernel/evl/thread.c#L2964) | 2964 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [observable_show](../../linux-evl/kernel/evl/thread.c#L2982) | 2982 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |
| [wchan_show](../../linux-evl/kernel/evl/thread.c#L3000) | 3000 | [§10.3](#section-10) | sysfs 输出与 PID 查询 |

<a id="section-15"></a>

## 15. 读完后用这些问题检查理解

1. 能否说明 evl_current、rq->curr、Linux current 在 inband 时为什么可能不同？
2. 能否区分 enqueue_new_thread、evl_enqueue_thread 和资源层添加 wait_next？
3. 能否解释唤醒为什么不一定立刻运行，unblock 为什么不等于 resume？
4. 能否说明 bprio/cprio/wprio、base_class/sched_class 的区别，以及为什么改优先级要重排资源等待队列？
5. 能否说明 kick、demote、cancel、detach 各自改变什么，又有哪些东西继续存在？
6. 能否解释 done 和 exited 两个 completion 的不同用途，以及完成通知为什么不能早于最后访问？
7. 能否画出 name、sstate、task、element 容器各自的释放时点？
8. 能否指出哪些入口已检查 evl_may_control，哪些 Linux/Dovetail 事件没有经过这些接口？

回答这些问题需要结合代码中的状态、引用、锁和阶段，而不是只背函数名。本篇描述的是当前机制及其已识别限制，不是对全部并发路径安全性的证明。
