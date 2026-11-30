# OOB 线程定向通知源码导读

我们只追踪一件事：**线程 B 在一个 EVL 事件上等待，线程 A 通知 B，B 随后继续执行。** 先沿这条正常路径读完，再对照 Linux 信号路径。这样可以亲自确认，哪些通知经过 `thread_fops`，哪些经过 `inband_event_notify()`，哪些使用之前改造的通知中继。

源码版本：linux-evl `458f163d4386`，libevl `07eeff23e0b8`。文中的源码链接定位到当前工作区的文件和起始行；带有行号范围的代码块是对应位置的原文节选，仅统一展示缩进。标明“教学示意”的代码才是为解释而写的。

这条路径的前提是：A、B 已完成 attach，采用适当的实时调度策略，当前在 OOB；事件和互斥锁已创建；没有待处理的 Linux 信号、异常或取消请求。当前实现仍可能因这些额外情况退回 IB，本篇的正常路径不能代替未来的安全隔离保证。

建议分三次读：第一次读第 1 至 4 节，看到 B 怎么进入等待；第二次读第 5 至 10 节，看到 A 怎么标记并唤醒 B；第三次读第 11 至 13 节，对照另外两种“通知”。

## 1 先打开仓库里真实使用这个接口的程序

打开 `libevl/tests/monitor-event-targeted.c`。这是定向事件通知测试：主线程是发送者，另外创建三个接收线程。我们把主线程叫 A，把其中一个接收线程叫 B。

先看接收线程的这一段：

打开 [libevl/tests/monitor-event-targeted.c:42](/home/lirk/xenoami/libevl/tests/monitor-event-targeted.c:42)，阅读第 42 至 53 行：

```c
__Tcall_assert(tfd, evl_attach_self("monitor-event-target:%d/%d",
                                        getpid(), pos));
p->tfd = tfd;
__Tcall_assert(ret, evl_put_sem(&p->sync));
__Tcall_assert(ret, evl_lock_mutex(&lock));

do {
        __Tcall_assert(ret, evl_wait_event(&event, &lock));
        last_receiverfd = tfd;
} while (!done);

__Tcall_assert(ret, evl_unlock_mutex(&lock));
```

`__Tcall_assert(ret, expression)` 是测试辅助宏。这里先只看它包住的 `expression`，把它理解为“执行这个调用并检查结果”。

按执行顺序读：B 先 attach，把自己的线程描述符存入 `p->tfd`；然后获取 `lock`；接着调用 `evl_wait_event(&event, &lock)`。等待返回以后，B 才写入 `last_receiverfd`。暂时记住：**等待函数返回之前，B 不会执行它下面那一行赋值。**

再看发送线程：

打开 [libevl/tests/monitor-event-targeted.c:87](/home/lirk/xenoami/libevl/tests/monitor-event-targeted.c:87)，阅读第 87 至 93 行：

```c
__Tcall_assert(ret, evl_usleep(1000));
__Tcall_assert(ret, evl_lock_mutex(&lock));
__Tcall_assert(ret, evl_signal_thread(&event, c[n].tfd));
__Tcall_assert(ret, evl_unlock_mutex(&lock));
__Tcall_assert(ret, evl_lock_mutex(&lock));
__Texpr_assert(last_receiverfd == c[n].tfd);
__Tcall_assert(ret, evl_unlock_mutex(&lock));
```

最重要的是连续三行：

```c
/* 教学示意：从测试代码中去掉测试宏。 */
evl_lock_mutex(&lock);
evl_signal_thread(&event, c[n].tfd);
evl_unlock_mutex(&lock);
```

`c[n].tfd` 是目标接收线程 B 的描述符。A 先拿锁，再指定通知 B，最后放锁。**后面的放锁是通知协议的一部分，不能从调用链中省略。**

这个测试把接收者设为更高优先级，并在重新拿锁后检查 `last_receiverfd`，验证指定接收者已经得到执行机会。测试中的 `evl_usleep()` 用来安排测试时序；它不是通用的“证明 B 已进入等待”的同步手段。测试还包含 Linux 创建和收尾代码，不是我们未来受保护应用的完整模板。

事件通知也不是保存任意多条消息的信箱：若目标尚未在该事件上等待，不能指望这次通知会被存下来，在目标以后等待时自动补发。

## 2 先认清四个对象

读下面的代码时，始终把这四个对象区分开：

| 对象 | 在例子中代表什么 | 关键内容 |
|---|---|---|
| 用户态 `struct evl_event` | 程序里的 `event` | 事件描述符、初始化标记、共享状态偏移 |
| 内核 event monitor | 内核中的事件对象 | 等待队列、关联的 gate、事件共享状态 |
| 内核 gate monitor | 程序里的 `lock` 对应的内核对象 | EVL 互斥锁、受它保护的事件链表、共享状态 |
| 内核 `struct evl_thread` | 接收线程 B | 当前等待通道、通知标记、运行状态、运行队列归属 |

这里的 **gate 是 monitor 子系统对互斥锁对象的称呼**。它与我们安全设计中的“可信域入口门”不是同一个概念。后面“退出 gate”表示释放应用互斥锁，不表示退出可信域。

用户态的事件对象定义如下：

打开 [libevl/include/evl/event.h:15](/home/lirk/xenoami/libevl/include/evl/event.h:15)，阅读第 15 至 28 行：

```c
struct evl_event {
        unsigned int magic;
        struct evli_monitor event;
        union {
                struct {
                        int efd;
                } active;
                struct {
                        const char *name;
                        int clockfd;
                        int flags;
                } uninit;
        } u;
};
```

`magic` 表示对象是否已初始化；`u.active.efd` 是事件对象的文件描述符；`event` 成员的类型是 `struct evli_monitor`，其中保存共享状态相对于 EVL 共享区域的偏移。

因此，名字相近的两个表达式不是一回事：

```text
event                    用户态 struct evl_event 指针
&event->event            其中保存共享状态偏移的内部描述
```

内核把事件和互斥锁都表示为 `struct evl_monitor`，通过 `type` 和 `protocol` 区分。打开 [内核 monitor.h:22](/home/lirk/xenoami/linux-evl/include/evl/monitor.h:22)，可以找到 `wait_queue`、`gate`、`mutex`、`events`、`sstate` 这些字段。

特别注意：**event 和 gate 各有一份 `sstate`。** 后面会分别设置两者的 `flags.signaled`，不能当成对同一个字段重复写入。

## 3 B 调用等待时把事件和互斥锁一起交给内核

打开用户库的等待函数：

打开 [libevl/lib/event.c:271](/home/lirk/xenoami/libevl/lib/event.c:271)，阅读第 271 至 276 行：

```c
int evl_wait_event(struct evl_event *event, struct evl_mutex *mutex)
{
        struct timespec timeout = { .tv_sec = 0, .tv_nsec = 0 };

        return evl_timedwait_event(event, mutex, &timeout);
}
```

`evl_wait_event()` 转交给 `evl_timedwait_event()`。这里全零的超时参数表示这个接口的无限等待形式。它等待的是另一个 EVL 线程，不是 Linux 辅助线程；即便如此，实际应用仍需根据自己的截止时间决定是否采用有超时的等待。

继续看 `evl_timedwait_event()` 中构造请求的部分：

打开 [libevl/lib/event.c:237](/home/lirk/xenoami/libevl/lib/event.c:237)，阅读第 237 至 245 行：

```c
req.gatefun = evli_monitor_fundle(&mutex->gate);
req.timeout_ptr = __evl_ktimespec_ptr64(timeout);
unwait.ureq.gatefun = req.gatefun;
unwait.efd = event->u.active.efd;

req.value = 0;          /* Only to please valgrind. */
pthread_cleanup_push(unwait_event, &unwait);
ret = oob_ioctl(event->u.active.efd, EVL_MONIOC_WAIT, &req);
pthread_cleanup_pop(0);
```

把三个参数逐个对上：

- `event->u.active.efd`：我要在哪个事件上等待。
- `EVL_MONIOC_WAIT`：我要执行等待操作。
- `req.gatefun`：等待时要释放、恢复时要重新获取的互斥锁对象句柄。

`fundle` 是 EVL 的对象句柄；文件描述符 `fd` 是另一种引用对象的方式。这里用事件 fd 选择事件对象，用请求中的 gate 句柄选择关联互斥锁。

`pthread_cleanup_push/pop` 登记的是取消清理动作；本节跟踪没有取消发生的正常路径，不把它展开成另一条调用链。

这次 `oob_ioctl()` 发给的是 **事件 fd**，所以进入 monitor 的文件操作入口，不是 thread 的文件操作入口：

```text
monitor_oob_ioctl()
  → __monitor_oob_ioctl()
  → __monitor_common_ioctl() 的 EVL_MONIOC_WAIT 分支
  → wait_monitor_oob()
  → wait_gated_event()
```

可以依次在 [monitor.c:1008](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:1008)、[monitor.c:882](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:882)、[monitor.c:692](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:692) 对照这条分发路径。先不展开计数信号量、位掩码等其他 monitor 协议。

## 4 内核把 B 放入等待队列然后释放互斥锁

打开 `wait_gated_event()`。先看它如何确认互斥锁：

打开 [linux-evl/kernel/evl/monitor.c:614](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:614)，阅读第 614 至 623 行：

```c
/* Find the gate monitor protecting us. */
gate = get_monitor_by_fundle(req->gatefun, EVL_MONITOR_GATE);
if (gate == NULL)
        return -EINVAL;

/* Make sure we actually passed the gate. */
if (!evl_is_mutex_owner(gate->mutex.fastlock, fundle_of(curr))) {
        ret = -EPERM;
        goto put;
}
```

`curr` 是正在执行这段等待调用的 B。内核查到 gate 后，检查 B 是否持有该互斥锁。不持有就返回 `-EPERM`。

接下来建立 event 与 gate 的关联：

打开 [linux-evl/kernel/evl/monitor.c:638](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:638)，阅读第 638 至 646 行：

```c
if (event->gate == NULL) {
        list_add_tail(&event->next, &gate->events);
        event->gate = gate;
        event->sstate->u.event.gate_offset = evl_shared_offset(gate->sstate);
} else if (event->gate != gate) {
        raw_spin_unlock_irqrestore(&gate->lock, flags);
        ret = -EBADFD;
        goto put;
}
```

这几行建立三种联系：

1. 把 event 加入 `gate->events`，让以后释放 gate 时能找到相关事件。
2. 在内核 `event->gate` 中保存 gate 指针。
3. 把 gate 共享状态的偏移发布到 event 的共享状态中，让用户库也能找到它。

如果同一个正在使用的 event 被要求关联另一个 gate，函数返回错误。源码上方的注释还明确区分了内核 `event->gate` 与用户可访问的 `gate_offset`：不能只信任用户态维护关联关系。

然后 B 加入事件等待队列，并释放应用互斥锁：

打开 [linux-evl/kernel/evl/monitor.c:653](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:653)，阅读第 653 至 663 行：

```c
raw_spin_lock(&event->wait_queue.wchan.lock);
evl_add_wait_queue_unchecked(&event->wait_queue, timeout, tmode);
raw_spin_unlock(&event->wait_queue.wchan.lock);

rq = evl_get_thread_rq_noirq(curr);
curr->info &= ~EVL_T_SIGNAL;
evl_put_thread_rq_noirq(curr, rq);

__exit_monitor(gate, curr); /* See comment in exit_monitor(). */

raw_spin_unlock_irqrestore(&gate->lock, flags);
```

`evl_add_wait_queue_unchecked()` 把 B 放入等待链表，并通过 `evl_sleep_on()` 设置等待状态。名字中的 `unchecked` 在这里与跳过持锁睡眠诊断有关，不表示省略所有同步保护。

`curr->info &= ~EVL_T_SIGNAL` 清除上一轮的定向通知标记。随后 `__exit_monitor(gate, curr)` 释放应用互斥锁。这样 A 才有机会拿到同一把锁、修改数据并通知 B。

释放内部自旋锁后，B 执行：

```c
ret = evl_wait_schedule(&event->wait_queue);
```

这行位于 [monitor.c:673](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:673)。它经 `__evl_wait_schedule()` 调用 EVL 的睡眠调度，B 在这里等待。不是调用 Linux 的 `wait_event()` 等待。

此时可以在纸上记下这个状态：

```text
B：在 event 的等待队列里，等待通道指向 event
event：知道关联的 gate 是 lock
lock：已被 B 释放，A 可以获取
```

## 5 A 调用的 evl_signal_thread 是用户库函数

现在回到 A。A 已经拿到 `lock`，执行 `evl_signal_thread(&event, B_fd)`。

打开完整的用户库函数：

打开 [libevl/lib/event.c:176](/home/lirk/xenoami/libevl/lib/event.c:176)，阅读第 176 至 192 行：

```c
int evl_signal_thread(struct evl_event *event, int thrfd)
{
        fundle_t fundle;
        int ret;

        ret = check_event_sanity(event);
        if (ret)
                return ret;

        ret = evli_signal_targeted(&event->event);
        if (ret == -ENODATA) {
                fundle = evli_monitor_fundle(&event->event);
                ret = oob_ioctl(thrfd, EVL_THRIOC_SIGNAL, &fundle) ? -errno : 0;
        }

        return ret;
}
```

先看签名：参数是 **事件指针和目标线程 fd**。这里没有 Linux 信号编号。

`check_event_sanity()` 检查对象；如果对象采用静态延迟初始化，它还可能创建对象。本篇假设初始化已完成。未来受保护阶段也应提前完成这类准备。

接下来最值得停下来看的，是：

```c
ret = evli_signal_targeted(&event->event);
if (ret == -ENODATA) {
    ...
}
```

这个 `-ENODATA` 在这里是内部约定：**用户态部分无法完成，需要继续调用内核。** 它不是最终返回给应用的“通知失败”。

展开这个内部函数：

打开 [libevl/lib/intrinsics/event.c:48](/home/lirk/xenoami/libevl/lib/intrinsics/event.c:48)，阅读第 48 至 61 行：

```c
int evli_signal_targeted(struct evli_monitor *event)
{
        struct __evl_monitor_sstate *gst;

        gst = get_lock_state(event);
        if (gst) {
                gst->flags.signaled = true;
                return -ENODATA;
        }

        /* No thread waits on this event. */

        return 0;
}
```

`gst` 指向关联 gate 的共享状态。有 gate 时，设置 `gst->flags.signaled`，再返回 `-ENODATA`。这个标记告诉后面的解锁操作：“有关联事件需要处理，不能直接在用户态完成解锁。”

`get_lock_state()` 如何找到 gate？

打开 [libevl/lib/intrinsics/event.c:25](/home/lirk/xenoami/libevl/lib/intrinsics/event.c:25)，阅读第 25 至 34 行：

```c
static struct __evl_monitor_sstate *
get_lock_state(struct evli_monitor *event)
{
        struct __evl_monitor_sstate *est = __evl_shared_memory + event->sstate_offset;

        if (est->u.event.gate_offset == EVL_MONITOR_NOGATE)
                return NULL;    /* Nobody waits on this event */

        return __evl_shared_memory + est->u.event.gate_offset;
}
```

它读取的是第 4 节发布的 `gate_offset`。如果偏移是 `EVL_MONITOR_NOGATE`，当前没有关联等待，定向通知函数直接返回 0，不调用线程 ioctl。

**返回 0 因而不等于 B 已经收到并处理了通知。** 即便存在其他等待者，后续内核仍需确认指定的 B 正在等待这个 event。

## 6 这一次 oob_ioctl 发给 B 的线程 fd

回看用户库的这一行：

```c
ret = oob_ioctl(thrfd, EVL_THRIOC_SIGNAL, &fundle) ? -errno : 0;
```

这里 fd 换成了 `thrfd`，即 B 的线程 fd；参数 `fundle` 则标识 event。

和第 3 节对比：

| 调用 | fd 选中谁 | 额外句柄选中谁 |
|---|---|---|
| B 等待 | event | gate，也就是 lock |
| A 定向通知 | B 的 thread | event |

`oob_ioctl()` 在 [libevl/lib/syscall.c:47](/home/lirk/xenoami/libevl/lib/syscall.c:47) 调用 `__evl_syscall(sys_evl_ioctl, ...)`。它使用 EVL 的系统调用入口，不是普通 `ioctl()` 的简单别名。

内核的分发关键代码是：

打开 [linux-evl/kernel/evl/syscall.c:109](/home/lirk/xenoami/linux-evl/kernel/evl/syscall.c:109)，阅读第 109 至 114 行：

```c
if (unlikely(is_compat_oob_call())) {
        if (filp->f_op->compat_oob_ioctl)
                ret = filp->f_op->compat_oob_ioctl(filp, request, arg);
} else  if (filp->f_op->oob_ioctl) {
        ret = filp->f_op->oob_ioctl(filp, request, arg);
}
```

我们跟踪普通非 compat 路径，即 `filp->f_op->oob_ioctl(...)`。B 的线程文件对象使用 `thread_fops`：

打开 [linux-evl/kernel/evl/thread.c:2461](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:2461)，阅读第 2461 至 2465 行：

```c
static const struct file_operations thread_fops = {
        .open           = evl_open_element,
        .release        = evl_release_element,
        .unlocked_ioctl = thread_ioctl,
        .oob_ioctl      = thread_oob_ioctl,
```

因此进入：

打开 [linux-evl/kernel/evl/thread.c:2326](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:2326)，阅读第 2326 至 2332 行：

```c
static long thread_oob_ioctl(struct file *filp, unsigned int cmd,
                        unsigned long arg)
{
        struct evl_thread *thread = element_of(filp, struct evl_thread);

        return __thread_oob_ioctl(thread, cmd, arg);
}
```

这里是第一次把 `B_fd` 对应的文件对象转成内核的 B 线程对象。`thread` 是目标 B；**正在运行这些代码的仍是 A**。

进入 `__thread_oob_ioctl()` 后找到：

打开 [linux-evl/kernel/evl/thread.c:2308](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:2308)，阅读第 2308 至 2313 行：

```c
case EVL_THRIOC_SIGNAL:
        ret = raw_get_user(eventfun, (__u32 *)arg);
        if (ret)
                return -EFAULT;
        ret = evl_signal_monitor_targeted(thread, eventfun);
        break;
```

`raw_get_user()` 从 A 提供的用户地址读取 event 句柄，随后调用 `evl_signal_monitor_targeted(B, event_handle)`。它没有调用内核那个同名的 `evl_signal_thread()`，也没有进入 Linux 信号系统。

## 7 内核标记 B 但此刻还没有真正唤醒 B

打开 [monitor.c:62](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:62)。函数先把 event 句柄解析成事件对象；随后执行：

打开 [linux-evl/kernel/evl/monitor.c:78](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:78)，阅读第 78 至 96 行：

```c
raw_spin_lock_irqsave(&target->lock, flags);

wchan = evl_get_thread_wchan(target);
if (wchan == &event->wait_queue.wchan) {
        event->sstate->flags.targeted = true;
        event->sstate->flags.signaled = true;
        raw_spin_lock(&target->rq->lock);
        target->info |= EVL_T_SIGNAL;
        raw_spin_unlock(&target->rq->lock);
}

if (wchan)
        evl_put_thread_wchan(wchan);

raw_spin_unlock_irqrestore(&target->lock, flags);

evl_put_element(&event->element);

return ret;
```

逐句解释：

`raw_spin_lock_irqsave(&target->lock, flags)` 获取 B 的内部自旋锁。它保护线程内部状态，不是应用的 `lock` 互斥锁。

`evl_get_thread_wchan(target)` 查找并按协议锁住 B 当前的等待通道。接下来只在这个条件成立时标记：

```c
wchan == &event->wait_queue.wchan
```

也就是：**B 确实正在等待 A 指定的 event。** B 若正在运行，或正在等另一个对象，就不在这次定向事件通知的作用范围内。

满足条件后，设置三个标志：

| 标志 | 所在对象 | 用途 |
|---|---|---|
| `flags.targeted` | event 的共享状态 | 这次事件采用定向唤醒 |
| `flags.signaled` | event 的共享状态 | 这个事件有通知待处理 |
| `EVL_T_SIGNAL` | B 的 `info` | B 是被选中的等待者 |

加上第 5 节用户态设置的 `gate->sstate->flags.signaled`，现在 gate、event 和 B 都有了相应记录。

**请在这段代码里找一下：没有 `evl_wake_up()`，也没有 `evl_schedule()`。** 这一步的主要结果是标记，而不是立即把 B 从等待队列取走。

源码注释要求调用者已经持有关联 gate 的互斥锁。这是调用协议；不要把它误读为这个函数内部已经完整验证了调用者持锁。前面的测试为什么先 `evl_lock_mutex()`，现在就能对应上了。

## 8 A 放锁时为什么不能走纯用户态快速路径

A 接下来执行 `evl_unlock_mutex(&lock)`：

打开 [libevl/lib/mutex.c:221](/home/lirk/xenoami/libevl/lib/mutex.c:221)，阅读第 221 至 235 行：

```c
int evl_unlock_mutex(struct evl_mutex *mutex)
{
        int ret;

        if (mutex->magic != __MUTEX_ACTIVE_MAGIC)
                return -EINVAL;

        ret = evli_tryunlock_gate(&mutex->gate);
        if (ret != -ENODATA)
                return ret;

        ret = oob_ioctl(mutex->u.active.efd, EVL_MONIOC_EXIT);

        return ret ? -errno : 0;
}
```

它先尝试 `evli_tryunlock_gate()`。打开这个函数，找到：

打开 [libevl/lib/intrinsics/gate.c:155](/home/lirk/xenoami/libevl/lib/intrinsics/gate.c:155)，阅读第 155 至 157 行：

```c
/* Do we have waiters on a signaled event we are gating? */
if (gst->flags.signaled)
        return -ENODATA;
```

这里检查的 `gst->flags.signaled`，正是第 5 节设置的 **gate 标记**。

所以，这次解锁不能只在用户态改一下锁拥有者就结束，而是返回内部状态 `-ENODATA`，使外层执行：

```c
oob_ioctl(mutex->u.active.efd, EVL_MONIOC_EXIT);
```

此时 fd 又换了：它是 **lock 对应的 monitor fd**，不是 B 的线程 fd，也不是 event fd。

对于递归互斥锁，中间层解锁可以只减少嵌套计数；本例是普通的一层持锁，进入最终释放路径。

内核调用关系如下：

```text
monitor_oob_ioctl()
  → __monitor_oob_ioctl()
      case EVL_MONIOC_EXIT
  → exit_monitor()
  → __exit_monitor()
```

在 [monitor.c:998](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:998) 可以找到 `EVL_MONIOC_EXIT` 分支；在 [monitor.c:276](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:276) 可以看到 `exit_monitor()` 验证锁拥有者、获取内部自旋锁、调用 `__exit_monitor()`，最后调用 `evl_schedule()`。

## 9 释放互斥锁时取出被标记的 B

`__exit_monitor()` 中这一段把前面的标记串起来：

打开 [linux-evl/kernel/evl/monitor.c:255](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:255)，阅读第 255 至 263 行：

```c
if (sstate->flags.signaled) {
        sstate->flags.signaled = false;
        list_for_each_entry_safe(event, n, &gate->events, next) {
                raw_spin_lock(&event->wait_queue.wchan.lock);
                if (event->sstate->flags.signaled)
                        wakeup_waiters(event, gate);
                raw_spin_unlock(&event->wait_queue.wchan.lock);
        }
}
```

先检查 gate 的 `signaled`。如果有通知，就沿着 `gate->events` 找到关联事件，再检查每个 event 的 `signaled`，调用 `wakeup_waiters(event, gate)`。

这就是第 4 节为什么需要把 event 挂进 `gate->events`。

`wakeup_waiters()` 的选择逻辑如下：

打开 [linux-evl/kernel/evl/monitor.c:158](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:158)，阅读第 158 至 173 行：

```c
if (evl_wait_active(&event->wait_queue)) {
        if (bcast) {
                evl_flush_wait_locked(&event->wait_queue, 0);
        } else if (sstate->flags.targeted) {
                evl_for_each_waiter_safe(waiter, n, &event->wait_queue) {
                        if (waiter->info & EVL_T_SIGNAL)
                                evl_wake_up(&event->wait_queue,
                                        waiter, 0);
                }
        } else {
                evl_wake_up_head(&event->wait_queue);
        }
        untrack_event(event, gate);
} /* Otherwise, spurious wakeup (fine, might happen). */

sstate->flags.all = 0;
```

本例没有广播，进入 `targeted` 分支。它遍历 event 的等待者，找出带有 `EVL_T_SIGNAL` 标记的线程，再调用 `evl_wake_up()`。我们在第 7 节给 B 设置的标记，现在被使用了。

这也解释了三种接口的区别：广播唤醒所有等待者；定向通知唤醒被标记的等待者；普通事件通知选择队首等待者。若在同一次持锁期间合并发生，代码优先处理广播。

处理后，event 的标志被清零；`__exit_monitor()` 随后调用 `__evl_unlock_mutex()` 释放应用互斥锁。整个处理还受到内部锁的保护，并不是“先任意唤醒，让 B 在 A 的临界区里直接执行”。

## 10 从等待队列回到 thread.c 再回到 B

打开 `wait.c`，看 `evl_wake_up()` 真正做什么：

打开 [linux-evl/kernel/evl/wait.c:86](/home/lirk/xenoami/linux-evl/kernel/evl/wait.c:86)，阅读第 86 至 96 行：

```c
if (list_empty(&wq->wchan.wait_list)) {
        waiter = NULL;
} else {
        if (waiter == NULL)
                waiter = list_first_entry(&wq->wchan.wait_list,
                                        struct evl_thread, wait_next);
        list_del_init(&waiter->wait_next);
        evl_wakeup_thread(waiter, EVL_T_PEND, reason);
}

return waiter;
```

本例传入指定的 B，因此不用选队首。函数把 B 从等待链表移除，然后调用：

```c
evl_wakeup_thread(B, EVL_T_PEND, 0);
```

又回到了 `thread.c`。外层获取线程和运行队列的锁，内层 `evl_wakeup_thread_locked()` 清除相应等待状态。接着看决定是否加入运行队列的部分：

打开 [linux-evl/kernel/evl/thread.c:682](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:682)，阅读第 682 至 688 行：

```c
if (!(thread->state & (EVL_THREAD_BLOCK_MASK|EVL_T_READY))) {
        evl_enqueue_thread(thread);
        thread->state |= EVL_T_READY;
        evl_set_resched(rq);
        if (rq != this_evl_rq())
                evl_opt_counter_inc(&thread->stat.rwa);
}
```

如果没有其他阻塞条件，而且还没在就绪队列里，就把 B 入队，设置 `EVL_T_READY`，请求重新调度。

**解除事件等待不等于 B 此刻必然获得 CPU。** 它还受其他阻塞条件、优先级、CPU 归属和调度策略影响。A 的 `exit_monitor()` 会调用 `evl_schedule()`，让调度器处理这次状态变化。

B 得到运行机会后，会从第 4 节的 `evl_wait_schedule()` 返回。正常成功路径随后执行：

```c
ret = __enter_monitor(gate, NULL);
```

见 [monitor.c:681](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:681)。也就是说，B 要先重新取得关联互斥锁，才能成功返回用户态的 `evl_wait_event()`。

最后，B 才执行测试里的：

```c
last_receiverfd = tfd;
```

真实应用应在关联互斥锁保护下，用循环检查自己的业务条件。一次等待成功返回不应被当成“业务条件一定满足”，当前用户库也允许部分中断表现为伪唤醒。

把这一路放在同一张时序图里：

```mermaid
sequenceDiagram
    participant B as OOB 线程 B
    participant K as EVL 内核
    participant A as OOB 线程 A
    B->>K: evl_wait_event(event, lock)
    K->>K: B 加入事件等待队列并释放 lock
    Note over B: 在 EVL 内等待
    A->>K: 获取 lock
    A->>K: evl_signal_thread(event, B_fd)
    K->>K: 标记 event 和 B，暂不唤醒
    K-->>A: 返回
    A->>K: evl_unlock_mutex(lock)
    K->>K: 找到被标记的 B，解除事件等待，释放 lock
    Note over K: 调度器决定运行顺序
    K->>K: B 恢复后重新取得 lock
    K-->>B: evl_wait_event 返回
    Note over B: 检查条件并继续处理
```

图中按处理顺序排列，并不意味着跨 CPU 时 A、B 的用户态返回存在固定先后关系。

## 11 对照内核另一个同名 evl_signal_thread

现在再打开 `kernel/evl/thread.c` 中的同名函数：

打开 [linux-evl/kernel/evl/thread.c:1447](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:1447)，阅读第 1447 至 1461 行：

```c
void evl_signal_thread(struct evl_thread *thread, int sig, int arg)
{
        if (EVL_WARN_ON(CORE, !(thread->state & EVL_T_USER)))
                return;

        if (EVL_WARN_ON(CORE, sig <= 0 || sig >= BITS_PER_LONG))
                return;

        trace_evl_inband_signal(thread, sig, arg);

        if (sig == SIGDEBUG)
                evl_inband_notify_set_value(&thread->inband_signals, arg);

        evl_inband_notify_post_bits(&thread->inband_signals, BIT(sig));
}
```

对比两个签名：

```c
/* 用户库：指定 event 和接收线程 fd。 */
int evl_signal_thread(struct evl_event *event, int thrfd);

/* 内核：指定目标线程、Linux 信号编号及附加参数。 */
void evl_signal_thread(struct evl_thread *thread, int sig, int arg);
```

它们属于不同代码环境，不是一个函数的两层封装。**前面第 6 节的 `EVL_THRIOC_SIGNAL` 分支调用的是 `evl_signal_monitor_targeted()`，没有调用这里的内核同名函数。**

内核这个函数把信号记录到 `thread->inband_signals`，通过 `evl_inband_notify_post_bits()` 交给之前改造的通知中继。IB 消费该记录后，调用 `deliver_inband_signals()`，最终执行：

打开 [linux-evl/kernel/evl/thread.c:1407](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:1407)，阅读第 1407 至 1420 行：

```c
static void send_inband_signal(struct task_struct *p, int signo, int sigval)
{
        struct kernel_siginfo si;

        if (signo == SIGDEBUG) {
                memset(&si, '\0', sizeof(si));
                si.si_signo = signo;
                si.si_code = SI_QUEUE;
                si.si_int = sigval | sigdebug_marker;
                send_sig_info(signo, &si, p);
        } else {
                send_sig(signo, p, 1);
        }
}
```

看到 `send_sig_info()` 和 `send_sig()`，就能确定它进入的是 Linux 信号系统。当前线程取消路径会用它发送 `SIGTERM`；部分健康监测通知会用它发送 `SIGDEBUG`。

这条路径的进度依赖 IB 消费通知，不适合继续承担我们计划中受保护线程的停止和关键同步操作。

如果应用调用的是 `pthread_kill()` 等 POSIX 信号接口，实际发送也使用 Linux 信号机制，并不会因为 A、B 原先都在 OOB 就变成第 5 至 10 节的 EVL event 通知。

## 12 对照 inband_event_notify 的接收方向

打开 Dovetail 的函数：

打开 [linux-evl/kernel/dovetail.c:319](/home/lirk/xenoami/linux-evl/kernel/dovetail.c:319)，阅读第 319 至 325 行：

```c
void inband_event_notify(enum inband_event_type event, void *data)
{
        check_inband_stage();

        if (dovetail_enabled)
                handle_inband_event(event, data);
}
```

这是同步调用，不是通知队列，也不因为调用处理函数就自动切换到 OOB。它把 Linux 发生的指定任务管理事件交给 EVL。

以 Linux 信号为例，Linux 在 `signal_wake_up_state()` 中先设置 pending 标志，再通知：

打开 [linux-evl/kernel/signal.c:759](/home/lirk/xenoami/linux-evl/kernel/signal.c:759)，阅读第 759 至 766 行：

```c
void signal_wake_up_state(struct task_struct *t, unsigned int state)
{
        lockdep_assert_held(&t->sighand->siglock);

        set_tsk_thread_flag(t, TIF_SIGPENDING);

        /* TIF_SIGPENDING must be set prior to notifying. */
        inband_signal_notify(t);
```

随后包装函数把它变为 `INBAND_TASK_SIGNAL`：

打开 [linux-evl/include/linux/dovetail.h:87](/home/lirk/xenoami/linux-evl/include/linux/dovetail.h:87)，阅读第 87 至 91 行：

```c
static inline void inband_signal_notify(struct task_struct *p)
{
        if (test_ti_local_flags(task_thread_info(p), _TLF_DOVETAIL))
                inband_event_notify(INBAND_TASK_SIGNAL, p);
}
```

`thread.c` 的 `handle_inband_event()` 接到这个类型后调用 `handle_sigwake_event()`。这个处理函数最后的关键语句是：

```c
evl_release_thread(thread, EVL_T_FREEZE);
evl_kick_thread(thread);
evl_schedule();
```

见 [thread.c:1836](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:1836)。这条路径可能打断原有等待，安排线程离开 OOB，由 Linux 处理信号。它没有第 7 节的“目标是否正在等待这个 event”的协议。

所以，之前的信号中继可能形成这样的往返：

```text
EVL 内核 evl_signal_thread(thread, sig, arg)
    → EVL 通知中继，等待 IB 消费
    → Linux send_sig / send_sig_info
    → 在需要通知目标时触发 inband_event_notify
    → handle_sigwake_event
    → 安排目标退出 OOB
```

而本篇的主线是：

```text
用户库 evl_signal_thread(event, B_fd)
    → EVL_THRIOC_SIGNAL
    → evl_signal_monitor_targeted，标记 B
    → A 释放关联互斥锁
    → EVL 等待队列唤醒 B
```

两条路径都可能使用“signal”这个单词，但对象、参数、时序和对执行域的影响都不同。

## 13 用这条调用链检查我们下一步的安全设计

纯 EVL event 的正常通知路径，不需要 Linux 信号投递，也不需要之前的 IB 通知中继。它可以作为受保护线程之间同步的基础。

但当前源码本身没有因此自动成为完整的可信通信实现。沿刚才读过的代码，可以准确列出还要保护的对象：

- 第 6 节：fd 到线程对象、句柄到 monitor 对象的解析关系，以及调用者身份。
- 第 5、7、8 节：用户库和内核共同使用的 event、gate 共享状态，不能让不可信 Linux 改写它们。
- 第 4、9、10 节：等待队列、线程状态、互斥锁和运行队列，必须遵守可信访问与生命周期规则。
- OOB 系统调用返回路径：不能仍因不可信 Linux 的 pending 信号而强迫受保护线程退回 IB。

同样，可信 A 若拿住互斥锁不释放，或始终不通知 B，B 仍可能一直等待。我们允许可信实时线程彼此依赖，但应用仍需要分析临界区时长、优先级和等待期限；“不依赖 Linux”不是自动满足所有实时截止时间。

读代码时最值得亲自确认的五个位置是：

| 要确认的问题 | 源码位置 |
|---|---|
| A 的通知具体发给哪个对象 | [libevl/lib/event.c:188](/home/lirk/xenoami/libevl/lib/event.c:188)，fd 是 B 的线程 fd |
| thread_fops 把请求交给谁 | [thread.c:2465](/home/lirk/xenoami/linux-evl/kernel/evl/thread.c:2465)，进入 thread_oob_ioctl |
| B 在哪里被选为目标 | [monitor.c:81](/home/lirk/xenoami/linux-evl/kernel/evl/monitor.c:81)，匹配等待通道后设置 EVL_T_SIGNAL |
| 为什么解锁时要进内核 | [libevl/lib/intrinsics/gate.c:155](/home/lirk/xenoami/libevl/lib/intrinsics/gate.c:155)，检查 gate 的 signaled |
| B 在哪里真正离开事件等待队列 | [wait.c:92](/home/lirk/xenoami/linux-evl/kernel/evl/wait.c:92)，移除链表节点并调用 evl_wakeup_thread |

跟到第五个位置，就已经亲自走完了“定向通知怎样变成线程唤醒”的核心路径。
