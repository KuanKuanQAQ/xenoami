# thread.c 改造复盘：已经改变的边界、当前问题与后续工作

本文对应内核 `458f163d438624027b464c183f76039885bb9e60`、libevl `07eeff23e0b818d3d4cc5f544ff6ed27276a70e6`，以原版内核 `5f5548b11fbd452dd73af0ea39beb85cbd2955f3` 为对照。分析日期：2026-11-16。

本文回答三个问题：thread 经历了什么修改；哪些文件中的改动影响 thread；接下来应该修改什么。配套的 [thread 生命周期源码导读](33-thread-lifecycle-guide.md)解释当前代码如何工作。两篇文档都以当前源码为准，历史设计稿中的判断不自动视为事实。

本次是源码和提交分析，没有修改实现，没有重新构建或运行 QEMU。下文将“可以直接核对的代码事实”“根据代码构造的并发时序”“尚需运行时复现的后果”分开表述。建议方案尚未实施。

## 阅读导航

- [1. 当前 thread 改造处在什么位置](#section-1)
- [2. 提交历史：直接改 thread.c 的实际上是哪几次](#section-2)
- [3. 通知改造：改变的不只是调用方式](#section-3)
- [4. 输入和查询路径改造](#section-4)
- [5. 控制权限改造的准确语义](#section-5)
- [6. 影响 thread 的关联修改地图](#section-6)
- [7. 优先修复的问题：依据、时序、建议和验证](#section-7)
- [8. 尚未完成的安全边界](#section-8)
- [9. 旧文档应怎样阅读](#section-9)
- [10. 推荐工作顺序与验收依据](#section-10)
- [11. 代码与文档入口](#section-11)

<a id="section-1"></a>

## 1. 当前 thread 改造处在什么位置

项目要保护的是可信实时任务，以及决定它们运行的 EVL 状态。现阶段仍然使用 Linux 任务作为线程的执行载体：Linux 管任务、地址空间、信号等机制，EVL 管 oob 调度、等待和定时器，Dovetail 协调两者。

因此，不能只问 thread.c 调了多少 Linux 函数。需要检查四条链：

1. **身份链**：当前调用者是谁，目标线程是谁，这些判断依赖哪里的指针和对象表。
2. **状态链**：哪些输入能修改线程状态、调度参数、定时器和运行队列。
3. **通知链**：EVL 要求 Linux 做事时，是否只登记请求，是否会反过来等待或信任 Linux 的结果。
4. **生命周期链**：创建、发布、异步使用、退出、最后引用和回收之间是否有明确顺序。

已经完成的工作主要集中在通知链和部分状态链：用可信记录替代 irq_work；保留睡眠截止日期的私有副本；收紧控制接口；整理查询路径。身份链和对象的物理归属仍有较大缺口，生命周期链则出现了需要优先处理的具体问题。

“运行在 inband”不自动意味着代码不可信。attach 和清理等代码即使运行在 inband，只要直接修改可信对象，就仍承担可信职责。反过来，函数位于 kernel/evl 目录也不保证其行为适合放进可信边界。

<a id="section-2"></a>

## 2. 提交历史：直接改 thread.c 的实际上是哪几次

沿当前分支、从原版到 HEAD，直接修改 thread.c 的项目提交如下。其他分支上内容相似的提交不重复计入。

| 提交 | 主题 | thread.c 的直接变化 |
|---|---|---|
| `daed79c1cd9b` | 纯 helper 迁移到 LKL | 引入 evl/lkl.h，创建线程时的 strncpy 改为 lkl_evl_strncpy |
| `2495805ce5b4` | 通知中继 | 初始化线程通知记录；改信号投递、内核线程启动通知；销毁时 drain |
| `7b70298bd41d` | 线程路径依赖截断 | 初始 CPU 输入约束、killall 打印移出锁、sysfs 快照 |
| `458f163d4386` | EVL 线程控制权限 | 增加线程计数和七个 inband 控制 ioctl 的身份检查 |

管道提交 `789a2167180f` 位于通知和线程截断提交之间，只修改 xbuf/proxy。它没有直接改 thread.c，但改变线程经管道执行 I/O 时的行为。

当前 thread.c 相比原版增加 265 行、删除 142 行，文件共 3047 行。这些差异并不是重新设计调度算法：sleep、wakeup、hold/release、周期等待、kick/demote、ptrace 协议的大部分逻辑沿用原版。

<a id="section-3"></a>

## 3. 通知改造：改变的不只是调用方式

### 3.1 切回 inband 的任务唤醒

原版 `evl_switch_inband_details()` 在 sched/core.c 中调用 `irq_work_queue(&curr->inband_work)`。thread.c 的回调通过 container_of 取回 evl_thread，再取 altsched.task 并唤醒 Linux 任务。

现在 sched/core.c 只 post `curr->inband_wakeup`。记录类型是 WAKE_TASK，cookie 在映射线程时设为对应 task_struct。中继把事件复制出来，inband 处理函数调用 wake_up_process。

这是把“操作 Linux 工作队列和回调访问可信线程”改为“操作可信记录、由 Linux 侧消费值”。切换协议仍有严格时序：先登记唤醒，清理 oob 运行状态，经 dovetail_leave_oob 清除 offstage 条件，再允许 Linux 接收并处理这次唤醒。不能因为换了通知设施就随意重排。

源码入口：[sched/core.c](../../linux-evl/kernel/evl/sched/core.c)，`evl_switch_inband_details()`；[thread.c](../../linux-evl/kernel/evl/thread.c)，`set_inband_notify_target()`。

### 3.2 内核线程的启动握手

新内核线程需要先映射成 EVL 线程，切到 oob，登记到线程链表，然后进入 DORMANT，等待创建者放行。

原版通过 irq_work 完成 kthread->done。现在使用 COMPLETE 类型的 done_notify；创建者从 wait_for_completion 返回后，还会 drain 该记录，确认中继不再使用它，再释放 DORMANT。

这一区分很重要：completion 已被触发，只说明消费者执行到了 complete；并不自动说明中继的 done 收尾已经结束。因此启动路径额外 drain 是有意义的。退出路径也必须满足同样严格的最后访问约束，见 §7.2。

### 3.3 每线程固定的信号记录

原版在 oob 每发一次信号就分配 sig_irqwork_data，保存 thread、信号号和参数，并持有 element 引用；Linux 回调发送信号后放引用、回收工作。

现在 evl_thread 内固定保存一条 inband_signals。evl_signal_thread 把信号号转换为位，累积进记录；SIGDEBUG 另保存一个原因码。deliver_inband_signals 遍历位集合，使用事件中的 task cookie 发送信号，不再从事件反查 evl_thread。

收益是每个线程的待投递信号记录占用有界。Linux 不投递时，不会继续按信号次数消耗可信堆。

行为变化和边界也要一起记录：

- 同一种信号可以合并，多次请求不是多条独立工作。
- SIGDEBUG 使用记录中的最后值，不应把它当作完整诊断历史。
- 当前实现拒绝 `sig <= 0` 或 `sig >= BITS_PER_LONG`。树内这里实际使用 SIGTERM 和 SIGDEBUG；不能把它解释成任意实时信号的完整排队接口。
- task_struct cookie 仍需要生命周期保证。可信记录还活着，不自动证明 Linux task 仍活着。
- drain 可以等待很久；它只出现在 inband 可睡眠清理路径，并没有提供恶意消费者不响应时的回收时限。

诊断观察点也有变化：原 inband_task_wakeup 回调中的 trace_evl_inband_wakeup 随回调删除，当前通用 WAKE_TASK 分支没有补同名事件；trace_evl_inband_signal 则从实际发送附近移动到可信侧登记请求的位置。分析 trace 时应把“请求已登记”和“Linux 已完成投递”区分开，不能沿用旧观察点的解释。

### 3.4 从引用保护转向 drain，必须重新核对不变式

现在销毁时要求“没有引用，所以不再产生新 post”，然后等待 PENDING/BUSY 清空。要成立，必须证明：

1. 所有可能 post 的路径都受对象生命周期约束。
2. 取消或撤销入口之后没有新的生产者。
3. BUSY 能准确表达所有尚未结束的消费者。
4. 消费者不再使用 cookie 之后，才释放 cookie 对应对象。
5. 对外宣布退出完成之后，清理者不再访问调用者可以释放的存储。

仅在最终 free 前增加 drain，不能代替这些证明。§7.2、§7.3 就是这组不变式上的缺口。

<a id="section-4"></a>

## 4. 输入和查询路径改造

### 4.1 初始 CPU 只是提示，必须受约束

pin_to_initial_cpu 读 task_cpu，先检查 nr_cpu_ids 上界，再检查可信 affinity，不合适则取可信掩码中的第一个 CPU。之后设置 Linux 亲和性，迁移 EVL 的运行队列归属。

这避免在初始化路径中未经范围检查就用 Linux CPU 值索引位图和 per-CPU 数据。nr_cpu_ids 是 unsigned int，因此当前比较也会把负 int 转换为大无符号值并拒绝；不应误报“负 CPU 必然漏检”。

但这只保护初次映射。sched/core.c 的 check_cpu_affinity 在之后重新进入 oob 时仍读取 task_cpu 并先构造 evl_cpu_rq；还可能扩展 thread->affinity。按更强的不可信 Linux 模型，必须一起复核，不能把初始路径的局部检查解释成完整的迁移隔离。

set_cpus_allowed_ptr 的返回值在这里没有处理；空掩码、CPU 可用性和热插拔假设也需要在完整 CPU 归属设计中说清楚。

### 4.2 sysfs 快照减少了锁内工作，但没有形成真正的门

新增三个函数：evl_thread_gate_sched、evl_thread_gate_stats、evl_thread_gate_wchan。它们锁内收集数据，放锁后复制给调用者。外层 show 再格式化、计算 CPU 使用率。state 使用 READ_ONCE；timeout、pid、observable 先取值，再放 element 引用、格式化。

lastperiod 仍保存在可信线程中，由 stats 门更新；它用于两次查询之间的统计，不是调度决策依据。这是查询账本，不应误认为是线程运行预算。

当前仍有三个限制：

1. 门接收 thread 指针和 out 指针，未经过可信句柄解析和输出区验证。
2. 局部结构仍在当前调用栈，没有独立可信栈。
3. sched_class->sched_show 仍在锁内执行 snprintf。锁外格式化只完成了外层部分。

更完整的方向是门返回调度类编号、RR 周期、quota 组号、TP 分区号等有界数值；格式化完全由外层承担。快照应整体初始化，明确其字节布局和输出范围。

查询也有资源成本。频繁读 sysfs 仍频繁获取可信锁，不能仅因为接口“只读”就忽略最坏延迟。wchan_show 还保留 evl_may_access_factory 检查，不能笼统写成所有属性对任何调用者都无条件开放。

### 4.3 killall 的打印移出了锁，但引用范围需要补足

移动打印的动机正确：thread_list_lock 在 oob 上也可能被获取，Linux printk 不应延长其持有时间。

但 element 引用只保护容器，不保证容器内所有资源都活到最后 put。name 在 uninit_thread 阶段提前释放，因此锁外打印存在 §7.1 的风险。需要同时解决锁占用和名字存活，不能为了修生命周期再简单把 printk 放回硬锁。

### 4.4 两项不在 thread.c 内的私有状态改造

do_oob_syscall 取消每次读取 current_cap 的检查，只依赖 evl_current 非空。attach 时提升 Linux capabilities 的代码仍存在。此后 Linux 凭据变化不再单独决定已 attach 线程能否发起 oob 调用；attach 准入因此更关键。

clock_sleep 把重启日期放到 restart_expires。Linux restart_block.fn 仍可影响“是否中断返回”，但不能再直接提供可信定时器使用的截止时间。这是减少一个数据依赖，没有消除信号对睡眠执行的全部影响。

<a id="section-5"></a>

## 5. 控制权限改造的准确语义

evl_may_control 等价于 evl_current 非空。授权粒度是“已 attach 的线程”，不是 uid、进程，也不是当前正在执行的 stage。

| 调用者 | 是否满足新检查 |
|---|---|
| 普通未 attach Linux 线程 | 否 |
| 当前在 inband 的 EVL 线程 | 是 |
| 当前在 oob 的 EVL 线程 | 是 |
| SCHED_WEAK 的 EVL 线程 | 是 |
| 其他进程中的 EVL 线程 | 是，但还需能取得目标对象 |

thread.c 的七个受限请求是 SET_SCHEDPARAM、SET_MODE、CLEAR_MODE、UNBLOCK、DEMOTE、SUSPEND、RESUME。检查位于 __thread_ioctl，因此普通 ioctl、compat 转接及相应 inband functl 共用它。正常 oob 入口已有 attach 条件，__thread_oob_ioctl 不重复该检查。

GET_STATE、GET_SCHEDPARAM 不增加身份检查；JOIN 等待对象销毁；DETACH_SELF 作用于调用者自己。EVL_THRIOC_SIGNAL 是面向 monitor 的定向事件，不是发 Linux SIGTERM 的 evl_signal_thread，不应把两者混为一谈。

保护范围还扩展到 control、clock 和 latmus：TP/quota 修改、quota 周期、gravity、EVL 设时都要求 EVL 身份；停止核心时，若存在用户线程则拒绝。

注意 evl_killall 自身仍拒绝 EVL 调用者；没有把它改成“EVL 线程可以批量杀其他 EVL 线程”。stop 的保护是在调用它之前增加存活线程检查，且该检查的并发完整性存在 §7.4 的问题。

<a id="section-6"></a>

## 6. 影响 thread 的关联修改地图

| 组件 | 改动与线程关系 | 尚存限制 |
|---|---|---|
| include/evl/thread.h | 增加固定通知、restart_expires、evl_may_control、计数声明；kthread 改 done_notify | 结构仍混有 Linux 和可信成员 |
| sched/core.c | 切 inband 的唤醒改中继 | 阶段切换、迁移、Linux task 耦合仍在 |
| syscall.c | 不再逐次读 Linux capability | 当前身份仍经 Dovetail 指针；fd 分派仍经 Linux file/f_op |
| clock.c | 私有重启日期、设时和 gravity 权限 | Linux CLOCK_REALTIME 变化仍影响 EVL realtime |
| control.c | TP/quota、周期、stop 检查 | 创建与 stop 未形成完整同步 |
| factory.c | 最后 put 改通知；修 flusher 指针和 getname 错误检查 | cdev/device/名称/释放队列仍混在 element 中 |
| crossing | 最后参与者退出改 COMPLETE 通知，pass 增加 drain | completion 仍嵌在结构中，清理依赖消费进度 |
| monitor / observable | Linux 等待队列另分配、通知中继、无条件通知 | 仍有混合锁和输入审计任务；线程 HM、等待和订阅直接受影响 |
| stax / work | oob 到 inband 的第一跳改中继 | 部分 Linux 对象仍嵌入，workqueue 第二跳仍在 |
| xbuf / proxy | 私有环计数、有界报告、通知中继；proxy 禁止普通 read/write | 主动阻塞 I/O 仍可能等待对端；对象身份未全解耦 |
| libevl proxy | 使用 oob I/O；未 attach 的标准输出有直接写回退 | 输出顺序可能与排队 proxy 数据不同 |
| libevl TP 测试 | 安装计划前先 attach | latmus -r 先 RESET 后 attach 的兼容问题还未改 |

这里“影响线程”不意味着这些组件都需要合并进 thread.c。它们分别拥有对象、等待队列、调度类或通知基础设施；后续应沿调用链修边界，保留职责划分。

<a id="section-7"></a>

## 7. 优先修复的问题：依据、时序、建议和验证

### 7.1 R1：锁外打印可能访问已释放线程名

**性质：本轮移动 printk 后暴露的生命周期问题，静态时序成立，未运行复现。**

代码位置：thread.c 的 evl_killall（约 1517–1544 行）、do_cleanup_current、uninit_thread（333 行 kfree(name)）。

| 时刻 | CPU A：killall | CPU B：目标线程退出 |
|---|---|---|
| 1 | 持 thread_list_lock，取得 element 引用，加入本地 kill_list | — |
| 2 | 放 thread_list_lock | 获得链表锁并 dequeue |
| 3 | 暂停或被调度走 | uninit_thread 释放 name |
| 4 | printk 读取 t->name | element 容器因 A 的引用仍未释放 |

容器存活与名字存活不是同一件事。debug 关闭时这条打印不执行，但不能以默认配置未触发证明生命周期正确。

可选修法：将诊断所需的身份复制为独立有界快照，或把不可变名字的释放绑定到最终对象释放。选择时需检查 timer/lockdep 对名字的引用、kthread 容器所有权和失败回滚，不能机械搬动一行 kfree。

验证应开启相关 debug，在多 CPU 上反复让线程自行退出与 killall 交错，使用 KASAN 并在放链表锁与打印之间制造受控延迟；同时量化锁内工作，确保修复没有重新把打印塞回硬锁。

### 7.2 R2：退出完成早于最后一次通知记录访问

**性质：通知改造新增 drain 后的顺序问题；存在调用者释放容器的具体路径，未运行复现。**

当前 thread_factory_dispose 的 ZOMBIE 分支先释放 observable/element 资源，complete_all(exited)，再 wake join_all，然后 drain inband_wakeup 和 inband_signals。

evl_join_thread 的契约明确说等待到对象完全拆除，以便调用者继续回收。latmus destroy_kthread_runner 在 evl_stop_kthread 返回后会 kfree(k_runner)，其中嵌着 evl_kthread。

可能时序是：A 完成 exited → B 的 join 返回并释放容器 → A 继续读取容器中的通知 flags。即使本次通知已经 idle，drain 至少也需要读取它，仍然是完成通知后的对象访问。

修复目标是把“对外完成”放在所有需访问可释放存储的工作之后，并审查 complete/wake 的执行环境。还要核对 final put、module 生命周期、kthread 启动失败和用户线程 kfree_rcu，不能只对用户线程路径做修补。

验证重点是跨 CPU 的内核线程创建/停止/释放循环，以及通知仍在投递时的退出。KASAN 配合在 complete 后注入延迟能扩大窗口。历史 hectic 通过不代表此窗口已覆盖，尤其有些驱动会把参与者绑在同一个 CPU。

### 7.3 R3：单个 BUSY 位不能表达多个 CPU 的在途投递

**性质：公共中继协议的并发风险，线程固定信号记录是使用者之一；需要运行时复现和协议修正。**

inband_notify.c 的 take 设置 BUSY、清 PENDING 后开始投递。post 只用 PENDING 去重，不检查 BUSY。记录的下一次 post 可以发生在另一 CPU，并进入该 CPU 的队列。

| 步骤 | 记录状态及动作 |
|---|---|
| 1 | CPU A take，BUSY=1，PENDING=0，A 的消费者尚未结束 |
| 2 | CPU B 再次 post，PENDING=1，记录进入 B 队列 |
| 3 | B take，BUSY 仍为 1，PENDING 清零；两个投递在途 |
| 4 | A done 清 BUSY，B 仍在使用事件/cookie |
| 5 | 若生产者已停止，drain 可能读到 PENDING=BUSY=0，过早返回 |

“每 CPU 的 inband IRQ 不嵌套”只能约束同 CPU 消费者，不能排除同一记录跨 CPU 同时投递。事件副本避免反复读取原记录，并不能自动保护 cookie 或 done 将要访问的记录。

设计可以选择每记录全局串行投递，或用准确的在途计数配合重排队协议；需要重新证明 post/take/done、内存顺序、oneshot、回调重入和销毁的全部组合。不能只把 BUSY 改名或多加一个屏障就认为完成。

验证应在受控测试记录上阻塞一个 CPU 的消费者，让另一 CPU 重投递并结束其中一次，然后观察 idle/drain。该测试验证中继协议，再增加线程信号及退出场景；单 CPU 测试不够。

### 7.4 R4：stop 检查没有封闭已经通过准入的 clone

**性质：原有创建窗口仍存在，新增“有用户线程就拒绝停机”并未完整覆盖；旧说明高估了保障。**

ioctl_clone_device 在 factory.c 593 行检查 evl_is_running，之后才 copy_from_user、激活 mm、构建线程。stop_services 先改 TEARDOWN，再数线程和 killall。没有覆盖这整个区间的创建登记或共同串行化协议。

可能时序：A clone 通过 RUNNING 检查后暂停；B stop 看到用户线程为零，完成遍历甚至停 tick；A 继续构造并 enqueue。另一个时序则让 A 在 count 之后、killall 之前入队，被普通 stop 取消。前者可能绕过遍历，后者违背新策略的保护意图。

所以“后面 killall 一定能收掉正在创建的线程”不成立；创建中的请求也不一定只有一个。建议引入可信准入状态与在途创建登记，让 stop 的决定覆盖已发布和创建中的线程。不能持硬自旋锁跨越用户拷贝和可睡眠分配，也不能仅在函数末尾再加一次无同步的状态读取。

验证需分别在准入检查后、绑定后、enqueue 前后插入受控暂停，同时执行 stop/start，检查既没有停止后的成功发布，也没有被策略禁止的取消。

### 7.5 R5：GET_STATE 返回字段错误

**性质：原版遗留、代码直接可见。** evl_get_thread_state 把 evl_rq_cpu 写给 cpu，又写给 state。修复应填入真实状态位，并用有明确状态转换的线程验证，而不是只验证 ioctl 返回成功。对应旧文档 B4。

### 7.6 R6：attach 失败回滚不完整

**性质：原版遗留；除 B5 外，本次进一步找到共享堆分配遗漏。**

- evl_init_thread 成功后，map_uthread_self 失败走 discard_unmapped_uthread。当前只处理定时器、链表和 sstate，不释放 name，也未对已注册 lockdep key 做配对注销。
- map_uthread_self 先分配局部 sstate，再 prepare_creds。后者失败直接返回，此时 thread->sstate 尚未赋值，清理函数无法回收这块共享堆内存。

应按资源获得顺序建立回滚表，区分“通用初始化尚未成功”“初始化成功但尚未绑定”“绑定成功后的设备发布失败”。不要直接用正常退出函数处理任意半初始化对象。

验证至少覆盖未 mlock、共享堆不足、prepare_creds 失败、observable 分配/设备创建失败、线程设备发布失败；检查 name、共享堆块、lockdep、capability 和对象引用是否恢复。

### 7.7 R7：查询返回结构未整体初始化

**性质：原版遗留、部分字段未赋值可直接核对；实际泄露字节受编译器自动初始化配置影响。**

thread_common_ioctl 的 attrs 和 statebuf 是未初始化局部变量。__get_sched_attrs 按调度类选择性填写 union。例如非 RR FIFO 不填 RR union，TP/quota 只填其字段；随后 raw_copy_to_user 拷整个结构。

查询接口应定义所有输出字节，整体清零再赋值，并检查 ABI 填充和统计关闭配置。新 sysfs 快照也适合整体初始化，特别是将来把完整快照交给不可信域时；不能把当前只格式化有效字符串和完整结构跨域输出视为同一件事。

### 7.8 另外三处应审计的原版状态操作

在制作逐函数导读时还发现以下代码与注释/字段语义不一致，暂不冒充已复现缺陷：

| 位置 | 当前代码 | 为什么要核对 |
|---|---|---|
| evl_release_thread_locked | 用 thread->info 检查 EVL_T_READY、EVL_T_KICKED | READY 定义属于 state；其数值与 info 的 WCHAN 重叠 |
| evl_join_thread | 用 thread->info 检查 EVL_T_DORMANT | DORMANT 定义属于 state；是否造成错误等待需专门构造 |
| set_time_slice | 先写 rrperiod，再验证 quantum 和调度类能力 | 失败返回可能留下已变更字段；失败原子性需核对 |

读代码时必须保留这些实际行为，不能按函数名或注释把代码自动解释成理想实现。建议独立于安全边界重构做最小复现，再决定补丁。

<a id="section-8"></a>

## 8. 尚未完成的安全边界

### 8.1 当前线程与目标线程的身份

evl_current 从 Dovetail 的 per-task 状态取 thread；evl_thread_from_task 也如此。fd 入口经过 Linux file、f_op、private_data 和 evl_file_binding；sysfs 经 device drvdata。

已有 fundle/namespace 和 functl，并不是完全没有句柄机制。但它没有消除全部 Linux 指针入口，也不等价于项目计划中的完整可信 per-process 句柄体系。

需要明确句柄的创建权限、作用域、失效与复用、对象类型、引用取得和 ZOMBIE 检查。对象身份一旦错误，即使优先级数值本身合法，也可能修改了错误的实时线程。

### 8.2 谁能够 attach

现在通过设备、mm 激活和映射条件的任务可以成为 EVL 线程。成为线程后，即满足 evl_may_control。设备权限是有用的部署约束，但在 Linux 内核本身不可信的模型下，不应成为唯一认证依据。

应先确定系统如何配置可信实时应用，再决定如何在可信侧记录准入事实。不能拿 Linux 给出的一个 pid 或路径字符串直接当可信身份；也不能把“增加一个白名单”当作已经解决加载、地址空间和身份绑定问题。

### 8.3 线程对象、Linux 辅助对象和用户共享区

evl_thread 中还嵌着 exited、element、altsched；evl_kthread 中还有 done。应按实际写者拆分，Dovetail 必需上下文单独列为底座协议。名字和 element.devname 是两个不同资源，也应分别标明拥有者。

sstate 的 state/info 是发布副本，不能作为可信调度状态读回。pp_pending 则是用户写入、与 mutex PP 快路径有关的输入，需要沿具体消费点验证。共享堆的映射范围和不同进程间可写性也需要单独审计，不能只检查 thread.c 中的赋值。

### 8.4 Linux 发起的事件仍能影响实时任务

信号会 kick，ptrace 会冻结和恢复，迁移会改变运行 CPU，退出/exec 会清理 EVL 绑定。尤其 trap 中读取 current->ptrace 后可能调用 freeze_siblings，影响同 mm 的其他 EVL 线程，旧文档“只影响当前线程”不准确。

如果目标包括恶意 Linux 下的任务持续运行，需要进一步控制任务和地址空间的权威状态；只让 Linux 先问 EVL、再由 Linux 自愿执行否决，并不足以对抗恶意内核。

同时不能直接忽略退出/迁移事件：底层执行上下文或地址空间已经改变时，继续使用旧状态可能破坏可信内存。这里必须形成生命周期协议，而非只增加一个权限判断。

### 8.5 剩余锁、日志和资源问题

note_trap、HM 失败提示以及其他文件的 printk 仍可位于实时路径；trace、用户地址访问和共享分配器也需要纳入依赖审计。sysfs 回调、线程链表遍历、等待通道 trylock 循环都不能在没有上界分析时被描述成“固定几条赋值”。

通知不消费时，单次发信号不再无限分配，但退出资源可能一直等待 drain。还需检查配额、失败处理和对象滞留是否跨线程扩大影响。将阻塞留在 inband 是必要的执行约束，不自动等于全部资源隔离成立。

<a id="section-9"></a>

## 9. 旧文档应怎样阅读

| 历史表述 | 当前更准确的解释 |
|---|---|
| sysfs 已经完全只传值、无可信指针 | 当前仍是普通 C 函数和裸指针；只是开始整理快照边界 |
| 所有格式化都移出了锁 | 外层移出，sched_show 回调仍在锁内格式化 |
| killall 持 element 引用，所以 name 安全 | name 在 uninit 阶段提前释放，引用不能推出这个结论 |
| drain 保证退出安全 | 必须同时保证生产者停止、消费者计数正确、完成通知在最后访问之后 |
| stop 后面一定能收掉创建中的线程 | 没有跨整个创建区间的同步保证 |
| ptrace 状态只影响自己 | freeze_siblings 可以影响同 mm 的其他 EVL 线程 |
| 初始 CPU 检查解决 CPU 输入问题 | 后续迁移/重新入 oob 还有其他路径 |

doc 28、30 是当时的设计记录，阅读其测试结果有价值，但应结合本篇的复核。文档记录“发现风险”不等于代码已修复。

<a id="section-10"></a>

## 10. 推荐工作顺序与验收依据

### 第一阶段：恢复可依赖的生命周期契约

优先处理 R1、R2、R3，建立“入口撤销后不再产生新工作、完成后不再访问可回收存储”的契约。把线程和中继放在一起验证，不将竞态拆成互不相关的局部修补。

并行于这一设计过程可做 R5–R7 的小补丁，但每个补丁应有独立、可解释的验证。R4 随创建/退出状态机一起收口。§7.8 的疑点先复现，不混入未经验证的顺手修改。

### 第二阶段：整理线程对象与入口

给每个成员明确归属、写者和回收者；把 Linux 等待和设备对象逐步移出可信对象；复用并完善可信句柄解析；把 sysfs 调度快照改为纯数值。保持中间版本可构建、可回归。

### 第三阶段：确定强安全模型下的任务控制权

结合 attach 准入、Dovetail task/mm 绑定、信号、ptrace、迁移和地址空间控制，明确当前仍必须信任什么，哪些服务可以故障而不损坏其他实时任务。该阶段需要架构决策，不能仅靠继续修改 thread.c 完成。

### 验证矩阵

| 场景 | 要验证的性质 |
|---|---|
| 高频 attach/detach、线程 exit、exec、fd 仍被其他线程持有 | 绑定、调度资源、element 和内存回收时点区分正确 |
| 内核线程跨 CPU 启停后立即释放容器 | join 返回后没有遗留访问 |
| 通知在多个 CPU 重投递并退出 | BUSY/在途数与 drain 相符 |
| attach 故障注入 | 名称、sstate、capability、定时器、引用均配对 |
| attach 与 stop/start 交错 | 不在停机后发布新线程，不非法取消已准入线程 |
| FIFO/RR/TP/quota 状态查询 | 字段、union 和填充均定义，失败不泄露旧栈内容 |
| 睡眠被信号打断并重启 | 私有截止日期生效，正常 EINTR/重启语义保留 |
| sysfs 并发读和退出 | 无悬空访问，锁占用与输出格式符合预期 |
| 信号、ptrace、迁移 | 对本线程及同 mm 线程的影响与明确策略相符 |

历史证据是 74/78 的默认 QEMU 回归、四万余次 sysfs 读取，以及 TP 两项各三次通过。74/78 包括 77 项 libevl 加 pipe-stress；四项失败为缺 gdb 的 ptrace-sync 和未启用调度类的三项 sched 测试。打开调度配置后的 quota 精度失败缺少同配置原版基线。它们证明已有正常路径曾运行，不覆盖本篇提出的所有时序和恶意输入。

<a id="section-11"></a>

## 11. 代码与文档入口

- [thread.c](../../linux-evl/kernel/evl/thread.c)、[thread.h](../../linux-evl/include/evl/thread.h)、[线程 ABI](../../linux-evl/include/uapi/evl/thread-abi.h)。
- [通知中继](../../linux-evl/kernel/evl/inband_notify.c)、[通知结构](../../linux-evl/include/evl/inband_notify.h)。
- [调度核心](../../linux-evl/kernel/evl/sched/core.c)、[系统调用](../../linux-evl/kernel/evl/syscall.c)、[factory](../../linux-evl/kernel/evl/factory.c)、[control](../../linux-evl/kernel/evl/control.c)、[clock](../../linux-evl/kernel/evl/clock.c)。
- [逐提交说明](commits/README.md)、[历史线程设计](28-thread.md)、[历史控制策略](30-control-policy.md)、[生命周期源码导读](33-thread-lifecycle-guide.md)。
