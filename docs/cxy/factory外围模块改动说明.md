# factory 以外模块的改动与理由

> 范围是 `linux-evl` 里除已删除的 `kernel/evl/factory.c` 和四份新 factory 文件以外、为这次拆分改过的模块。`build`、设备操作表和对象自己的同步逻辑没有改。跟着改，是因为公共头 `evl_element` 不再携带 Linux 设备，宿主 `show`/`store` 不能再碰到真实对象。

公共约束就三条，后面每个文件都对着它：

1. 宿主读属性只格式化已经发布的文本，不调用 `evl_get_element()`，不拿调度锁。
2. 宿主写属性不修改可信状态。影响运行、时钟补偿、配额和域内网络表的 `store` 去掉或改成直接返回错误。
3. `element.rcu` 已经从公共头删除。原先 `kfree_rcu(obj, element.rcu)` 是为了等嵌在 element 里的 `cdev` 被 `__fput` 用完。cdev 挪到单独分配的外壳之后，最后一次引用退出再 `kfree` 即可。

## `kernel/evl/control.c`、`include/evl/control.h`

**代码。** 五个 `show` 都改成 `evl_host_show()`，字段分别是 `EVL_XF_STATE`、`ABI`、`CPUS`、`QUOTA`、`TP`。`state_store()` 和 `quota_period_store()` 的函数体换成 `return -EROFS`，属性宏仍是 `DEVICE_ATTR_RW`。新增 `evl_control_publish_factory()`，按原格式写入 ABI 数字、cpulist、时间分区个数和配额周期。`set_evl_state()` 写完 `evl_runstate` 后调用 `evl_publish_runstate()`，用原来的 `state_labels[]` 发布 `"disabled\n"` 这类文本。`start_services()` / `stop_services()` 改由新的 `evl_control_start()` / `evl_control_stop()` 转调。

**理由。** 原来的 `state_store()` 在 sysfs 回调里直接启动或停止实时核，`quota_period_store()` 直接改配额周期。这是宿主写可信控制状态。读路径如果继续 `atomic_read(&evl_runstate)` 或调用 `evl_get_quota_period()`，读的是活数据而不是已发布副本。发布点放在 `set_evl_state()` 和 `evl_set_quota_period()`，是因为状态本来就在这两处改变，sysfs 只负责把已提交的字符串打出来。保留 `DEVICE_ATTR_RW` 是为了让根用户的写入进入 `store` 并得到 `-EROFS`，而不是在 sysfs 权限检查处得到 `-EACCES`，这样 `evl start` / `evl stop` 能区分“文件不可写”和“内核拒绝这次控制”。

## `kernel/evl/clock.c`

**代码。** `gravity_show()` 改为 `evl_host_show(dev, EVL_XF_GRAVITY, buf)`。`gravity_store()` 删掉了解析 `i/k/u` 和调用 `evl_set_clock_gravity()` 的循环，改为 `return -EROFS`，宏仍是 `DEVICE_ATTR_RW`。新增 `evl_clock_publish()`，格式仍是 `"%Ldi %Ldk %Ldu\n"`。`set_coreclk_gravity()` 在 `clock->gravity = *p` 之后调用它。工厂表增加 `.sample = clock_sample`，创建设备时写第一份。

**理由。** 原来的 `gravity_show()` 通过 `evl_get_element_by_dev()` 拿到时钟再读三个补偿值，读的同时 pin 住对象。`gravity_store()` 在宿主上下文改补偿，而补偿会挪动之后每一个 EVL 定时器。补偿的可信写入点本来就是 `set_coreclk_gravity()`，快照跟在赋值后面，宿主看到的是已经写进 `clock->gravity` 的值。文本格式不动，`latmus` 仍按 `i/k/u` 三个字段读。

## `kernel/evl/thread.c`

**代码。** `state_show`、`sched_show`、`timeout_show`、`stats_show`、`observable_show` 改为 `evl_host_show()`。`pid_show`、`wchan_show`、`evl_thread_gate_wchan()` 以及属性表里的 `pid`、`wchan` 删除。新增 `evl_thread_publish()`：读 `thread->state`，调用原有的 `evl_thread_gate_sched()` 和 `evl_get_thread_timeout()`，再格式化统计，写入五个导出槽。工厂表增加 `.sample = thread_sample`。

`evl_thread_gate_stats()` 删掉这两行：

```c
thread->stat.lastperiod.total = s.total;
thread->stat.lastperiod.start = rq->last_account_switch;
```

统计用法仍用 `lastperiod` 里已有的起点来算区间，但采样不再改它。未打开 `CONFIG_EVL_RUNSTATS` 时，`format_thread_stats()` 仍写入 `"0 0 0 0 0 0\n"`。

`thread_factory_dispose()` 中用户线程的 `kfree_rcu(thread, element.rcu)` 改为 `kfree(thread)`。

**理由。** 原来七个 `show` 都先 `evl_get_element_by_dev()`。其中 `stats_show()` 会改 `stat.lastperiod`，也就是读 sysfs 会推动可信侧的统计窗口。`wchan_show()` 会拿 `thread->lock` 并关中断。这两处是宿主读路径上的写和锁。`pid` 是 inband 任务号，纯域内线程没有可公开的宿主 PID，默认不建这个文件，避免把承载线程的 PID 填进去。`wchan` 是等待通道名，默认不导出，读取也不再进调度锁。

`lastperiod` 仍留给调度器自己的记账。采样只读它，所以重复 `cat stats` 不会把窗口往前推。对象创建提交后 `sample` 写第一份；之后要更新文本，需要在可信路径上再调 `evl_thread_publish()`。当前调用点是工厂的 `sample`，不是每次上下文切换。

## `kernel/evl/xbuf.c`

**代码。** `struct xbuf_ring` 增加 `struct evl_xbuf *owner`。`xbuf_factory_build()` 里两个环的 `owner` 都指回所属 xbuf。`tend_publish()` 在 `atomic_set_release(&ring->sh->fill, ...)` 之后调用新的 `xbuf_publish()`。`xbuf_publish()` 一次格式化四个数：`ibnd.t.fill`、`ibnd.bufsz`、`obnd.t.fill`、`obnd.bufsz`。没有 `export_id` 时直接返回。`rings_show()` 只调用 `evl_host_show()`。工厂表增加 `.sample = xbuf_sample`。`xbuf_factory_dispose()` 改为 `kfree(xbuf)`。

**理由。** 原来的 `rings_show()` 对两个环各读一次 `fill`，中间还 pin 对象。宿主读和水位置更新不是同一次采样。`tend_publish()` 本来就是可信端认定 `fill` 的地方，两个环通过 `owner` 找回同一个 xbuf，才能在这一处把四个数写进同一份快照。私有 xbuf 没有导出项，`export_id` 为 0，这条路径什么都不做，也不会因此去建宿主目录。

## `kernel/evl/monitor.c`

**代码。** `EVL_MONIOC_BIND` 里 `bind.eids.minor = mon->element.minor` 改为 `mon->element.slot`。`state_show()`、`DEVICE_ATTR_RO(state)`、`monitor_groups` 整段删除，工厂表不再设置 `.attrs`。`monitor_factory_dispose()` 改为 `kfree(mon)`。

**理由。** `minor` 字段已经从公共头去掉，槽号是 `slot`。这个值仍通过 ioctl 交回用户态，名字还叫 `eids.minor`，含义是实例槽，不是宿主设备号。

`state_show()` 在 gate 类型上会查出锁主的 element 名字和 `evl_get_inband_pid()`。锁主标识没有单独批准可以公开。如果继续输出，或者在不能公开时改打印“无锁主”，都会让读文件的人分不清“真的没有锁主”和“锁主被藏起来了”。所以这个属性不注册。monitor 的加锁、等待和优先级继承不在这条 sysfs 路径上，那些代码没动。

## `kernel/evl/net/net.c`、`kernel/evl/net/ethernet/input.c`、`include/evl/net.h`

**代码。** 四项属性从 `DEVICE_ATTR_RW` 改为 `DEVICE_ATTR_RO`，四个 `store` 函数删除。`vlans_show` 和 `ipv4_solicit_timeout_show` 改为 `evl_host_show()`。新增 `evl_net_publish_factory()`，把 `evl_net_show_vlans()` 的文本和 `evl_net_ipv4_solicit_timeout` 写入 net 单例的导出槽。`evl_net_init()` 在 `sock_register()` 成功后调用它。

`ipv4_routes_show` 和 `ipv4_arp_show` 仍用 `current->nsproxy->net_ns` 调用原来的显示函数。

`evl_net_store_vlans()` 保留在 `ethernet/input.c`。位图 `bitmap_copy()` 成功后调用 `evl_net_publish_factory()`。`include/evl/net.h` 增加这个函数的声明。

**理由。** VLAN 位图和 solicit 超时是网栈使用的全局量。路由和 ARP 的写操作会清空调用者所在宿主 netns 里 EVL 使用的表。两侧表还没拆开时，sysfs 上的写入口会碰到域内仍在用的状态，所以四项都不再提供 `store`。VLAN 和超时的读改为快照，发布点在初始化，以及仍然存在的 `evl_net_store_vlans()` 内核路径。路由和 ARP 的读本来就是“当前进程的宿主 netns”，数据属于宿主，显示函数留在 `show` 里，不经过导出槽。

## `kernel/evl/sched/quota.c`

**代码。** `evl_set_quota_period()` 在 `WRITE_ONCE(quota_period, period)` 之后调用 `evl_control_publish_factory()`。文件增加 `#include <evl/control.h>`。

**理由。** sysfs 已经不能改配额周期。周期若由内核里别的调用者改掉，control 的导出文本要跟着变，否则宿主一直读到旧数字。发布放在赋值之后，读到的是已经写进 `quota_period` 的值。`on_each_cpu_mask()` 重置补充定时器的原有逻辑留在这次发布之后。

## `kernel/evl/observable.c`、`kernel/evl/proxy.c`

**代码。** `observable_factory_dispose()` 和 `proxy_factory_dispose()` 各把一行 `kfree_rcu(..., element.rcu)` 换成 `kfree(...)`。工厂表、`build` 和文件操作没有改。这两类原来就没有自定义属性组。

**理由。** 与 xbuf、monitor、thread 相同：`element.rcu` 不存在了，推迟释放是为了嵌在对象里的 cdev。析构运行时，文件侧的 oob 引用已经在 `evl_release_file()` 里等完，类型 `dispose` 由最后一次 pin 退出触发，容器可以在这里直接释放。

## 这些文件没有改什么

各模块的 `fops`、ioctl 命令号、`build()` 里构造容器的步骤、monitor 的锁和等待、xbuf 环上的下标和门，都没有因为这次 factory 拆分而改语义。用户态 clone 请求仍进原来的 `build()`。变的是 factory 在 `build()` 返回之后如何提交、如何给宿主一份文本，以及 `dispose` 末尾如何还内存。
