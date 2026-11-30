# factory 代码改动说明

> 对照实现：`linux-evl` 子仓库。原 `kernel/evl/factory.c`（969 行）已删除，由四份新文件接替。类型模块只改了“谁采样、谁排版、谁释放容器”。

读代码时先看这条链，再进单个文件：

```
ioctl_clone_device          factory_lkl.c
  fac->build                 各类型，仍负责自己的容器
  evl_lkl_finish
    evl_commit_element       factory_core.c   名字进入对象表，状态改为 LIVE
    evl_host_publish         factory_linux.c  失败只打日志，不回滚对象
    evl_lkl_private_fd       私有实例才安装 fd
    fac->sample              类型把文本写入导出槽
  evl_bind_file              文件里只留下 bind_id / bind_gen

cat 属性
  show()
    evl_host_show            只读外壳上的 export_id，再拷快照文本

最后一次 evl_put_element
  evl_dispose_element
    普通上下文：当场 evl_host_retire + fac->dispose
    oob / 关中断 / workqueue：只挂 reclaim_list，回收线程再做同样两步
```

宿主拆设备在 `shell_drop_work()` 里，可信析构不等这个工作项。

## 1. 公共头

### `include/evl/factory.h`

`struct evl_factory` 去掉了嵌在里面的 `class`、`cdev`、`minor_map`、`hash_lock`。这些改挂到不透明的 `struct evl_factory_z *z`，定义在 `factory_internal.h`，类型模块填工厂表时碰不到。新增可选回调 `sample()`：对象提交并建好导出项之后由 factory 调用，用来写第一份快照。

`struct evl_element` 只留身份：

| 字段 | 作用 |
|---|---|
| `slot` / `gen` | 槽号和代次。槽号仍通过 clone 的 `eids.minor` 交回用户态，但它不是宿主设备号 |
| `name[]` | 最多 64 字节的名字副本 |
| `ns_node` | 原有引用计数，pin 仍走 `evl_get_element` / `evl_put_element` |
| `reclaim` | 挂在可信回收队列上的节点 |
| `export_id` | 导出表下标，0 表示没有宿主视图 |
| `state` | `PREP` / `LIVE` / `RETIRED` |
| `disposed` | `cmpxchg` 一次，保证 `dispose` 只进一次 |
| `boot_owner` | 核心对象的初始引用不随文件关闭释放 |
| `efd` | 私有实例安装成功后的 fd 号，没有文件指针 |

删掉的成员：`cdev`、`dev`、`devname`、`hash`、`fpriv`、`rcu`、`flush`、`put_call`。

`element_of(filp)` 不再 `container_of` 文件里的 element 指针。它调用 `evl_resolve_binding()`，用 `filp->private_data` 里的绑定 ID 查表。`evl_get_element_by_dev()` 删了，sysfs 不能再从 `drvdata` 取出 element。

`EVL_XF_*` 是每个导出项内部的字段槽号。同一个数字在不同工厂里含义不同：control 的 0 是 `state`，xbuf 的 0 是 `rings`，clock 的 0 是 `gravity`。

### `include/evl/file.h`

`struct evl_file_binding` 原来内嵌 `struct evl_element *element`。现在是：

```c
u32 bind_id;
u32 bind_gen;
bool has_efile;
```

`has_efile` 为真时才走 `evl_open_file()` / `evl_release_file()`。clone 设备持有的那次绑定只为了扣初始引用，没有 oob 文件状态，所以 `has_efile` 为假。

### `include/evl/control.h`

`set_evl_state()` 在写 `evl_runstate` 之后调用 `evl_publish_runstate()`，把新状态文本推进 control 的导出槽。另外导出三个函数：`evl_control_start()`、`evl_control_stop()`、`evl_control_publish_factory()`。前两个是原来 sysfs 里 `start_services()` / `stop_services()` 的对外入口。

### `include/evl/net.h`

在 `CONFIG_EVL_NET` 下增加 `evl_net_publish_factory()` 声明，给 VLAN 位图更新和网络初始化用。

## 2. 四个新文件

`kernel/evl/Makefile` 用下面四项替换 `factory.o`：

```
factory_core.o factory_boot.o factory_lkl.o factory_linux.o
```

`kernel/evl/factory_internal.h` 只给这四份文件用。里面是三张表的结构：

- `evl_factory_z`：每工厂一块。`slot_map` 是对象槽，`host_minor` 是宿主设备号，两张位图分开。`slot[]` 在提交后指向 element。`export_id` 给单例工厂（control、net、poll）用。
- `evl_export`：固定 256 项。`snap` 是序号加 8 段文本。`shell` 指向宿主外壳，element 里不放这个指针。`retire_call` 的 cookie 是外壳，不是 element。
- `evl_host_shell`：单独分配。`device` 和 `cdev` 都在这里。`drvdata` 指回外壳自己。`drop_work` 在宿主工作队列里拆设备，`rcu` 也在外壳上，用来等工作项返回后再释放外壳。

阶段枚举 `EVL_STAGE_PREPARING` / `SEALED` / `STOPPING` 也在这个头里。

### `factory_core.c`：对象、绑定、快照、回收

对象槽在 `evl_init_element()` 里用 `slot_map` 占上，状态是 `PREP`，此时名字还不能被按名打开。`evl_init_user_element()` 用 `strncpy_from_user()` 把名字拷进 `e->name`，超长返回 `-ENAMETOOLONG`，不再调用 `getname()`。

`evl_commit_element()` 在工厂锁下查重名，通过后把状态改成 `LIVE`。查重扫的是本工厂的 `slot[]`，比较的是可信名字副本。

`evl_destroy_element()` 清槽、把该槽的 `gen` 加一。代次先变，槽才能复用，旧绑定对不上新对象。

导出文本的协议在 `snap_publish()` / `snap_copy()`：

1. 写者把 `seq` 设成奇数。
2. 写 `text[field]`，置上 `valid` 位。
3. 把 `seq` 设成下一个偶数。
4. 读者只有前后两次读到同一个偶数才拷走这段文本。奇数或两次不一致就再试，最多 8 次，仍不稳定则返回 `-EAGAIN`，调用方保留自己的旧缓冲。

`evl_export_publish()` 按 element 的 `export_id` 写。`evl_factory_publish()` 按单例工厂的 `z->export_id` 写。写者拿 `export_lock`。`evl_export_revoke()` 把代次加一并置 `hidden`，此后 `evl_export_copy()` 对旧外壳返回 `-ENODEV` 或 `-EIO`。`evl_hide_element()` 只置 `hidden`，线程退出时用来挡住 sysfs，还不释放对象。

绑定表 `bindings[4096]`。`evl_bind_file()` 分配空槽，记下 `obj_gen`，把 `bind_id`（下标加一）和 `bind_gen` 放进文件。`get_ref` 为真时先 `evl_get_element()`。`evl_resolve_binding()` 核对 `live`、`bind_gen`、`element->gen` 和 `LIVE` 状态。`evl_unbind_file()` 先等 oob（如果有 `efile`），再清槽，最后 `evl_put_element()`。

回收：

- `evl_dispose_element()` 用 `disposed` 保证只进入一次，并把状态改成 `RETIRED`、撤销导出。
- `reclaim_async()` 在 oob、硬中断关闭、`current_work()` 或自检强制排队时为真。这时只 `list_add_tail` 到 `reclaim_list`，再用 `evl_inband_notify_post()` 唤醒 `reclaim_wait`。链表锁是 `reclaim_lock`，不是 Linux 等待队列的锁。
- 其它情况调用者当场跑 `reclaim_body()`：先 `evl_host_retire()`，再 `fac->dispose()`。
- 线程 `evl_reclaim` 把队列摘下来逐个跑 `reclaim_body()`。它由宿主调度，但不拿宿主设备锁，也不等拆设备完成。

`evl_factory_clone_status()`：`STOPPING` 返回 `-ESHUTDOWN`；`SEALED` 返回 `-EPERM`；域内前端没注册成功返回 `-ENODEV`。

`evl_factory_snap_selftest()` 把序号钉成奇数，确认拷贝失败且缓冲仍是上一份 `"old\n"`，再发布 `"abi\n"` 并确认能读回。

### `factory_linux.c`：宿主外壳

`evl_host_boot_start()` 创建 class `evl` 和一段设备号。单例工厂用这个 class，节点名是 `evl/<名>`。可克隆工厂各自 `class_create(fac->name)`，实例节点名是 `evl/<类型>/<名>`。单例的 `type.devnode` 置空，避免盖住 class 的 `evl/%s`。

`evl_host_publish()` 只给 public 或 core 对象建外壳。私有用户对象直接返回 0，不注册 device。public 对象另从 `host_minor` 取设备号并 `cdev_add`；只展示、不对外打开的 core 对象 `devt` 为 0，没有 cdev。属性组用工厂原来的 `fac->attrs`。外壳指针写入导出项，不写入 element。

`evl_host_add_frontend()` 注册 clone 节点或单例节点。clone 传入的属性组被丢掉，节点上没有实例属性。注册失败把 `z->domain_ok` 清掉并打印“没有宿主后备设备”。

`evl_host_retire()` 用 `xchg` 拿走 `export->shell`，再 `evl_inband_notify_post()`。回调 `shell_retire_call()` 只把外壳标死并 `schedule_work()`。`shell_drop_work()` 里才 `cdev_del` 和 `device_unregister`，然后 `kfree_rcu` 外壳自己的 `rcu`。`evl_host_show()` 从 `dev_get_drvdata()` 拿外壳，外壳已死返回 `-ENODEV`，否则 `evl_export_copy()` 再 `sysfs_emit()`。

### `factory_lkl.c`：创建、打开、安装 fd

`evl_lkl_fd_install()` 是唯一的 `fd_install()` 调用点，并给 `evl_lkl_installs` 计数。当前镜像没有嵌套的 `lkl_start_kernel()`，这个函数仍调用宿主的 `fd_install()`。域内身份不靠这次安装得到，而靠随后写入的绑定 ID。

`evl_lkl_private_fd()` 沿用匿名 inode：先换成空 `fops` 再绑定，绑定成功后换回类型的 `fops`，然后 `get_unused_fd_flags` 和 `evl_lkl_fd_install()`。绑定带一次额外引用，对应文件释放时的那次 put。

`evl_lkl_finish()` 是提交点：

1. `evl_commit_element()`。私有且非 core 的失败在这里 `evl_dispose_element()`；public 留给调用者处理，避免和原来的错误路径重复释放。
2. public 或 core 调用 `evl_host_publish()`。失败只 `printk`，函数继续返回成功。
3. 私有、非 core、非 owned 才安装匿名 fd。
4. 调用 `fac->sample()`。

`ioctl_clone_device()` 先看 `evl_is_running()`，再看 `evl_factory_clone_status()`。工厂从 `i_cdev` 反查到 `evl_host_shell`，再取 `shell->fac`，不再 `container_of` 到 `evl_factory`。`build()` 之后 `evl_lkl_finish()`，再 `evl_bind_file(filp, e, false, false)`：这次绑定不另加引用，它消耗 `evl_init_element()` 留下的那次初始引用。用户态拿回的 `minor` 是 `e->slot`。

`evl_open_element()` 从 `i_cdev` 得到外壳，用 `export_id` 和外壳记下的 `gen` 找对象，pin 之后绑定。外壳已死、代次不符或对象已退役，返回 `-ENODEV` 或 `-ESTALE`。

`evl_create_core_device()` 置上 `__EVL_CLONE_CORE`，必要时 `strscpy` 内核名字，走 `evl_lkl_finish()`，成功则 `boot_owner = true`。`evl_remove_element_device()` 只撤销导出并 `evl_host_retire()`，不调用类型 `dispose`。

`evl_lkl_attach_factory()` 给 `EVL_FACTORY_SINGLE` 和 `EVL_FACTORY_CLONE` 注册前端。失败时把 `domain_ok` 清掉并返回 0，调用方不会再注册第二个同名设备。`evl_may_access_factory()` 仍读 `current_cred()`，只和工厂打开时记下的 `kuid` 比较；wchan 已经不走这条路径。

`register_owned_element()` 仍把 `e->owned` 挂到 Dovetail 的 `oob_mm_state->elements`。进程退出时 `thread.c` 的 `drop_owned_elements()` 对这条链做 put。这条链还在宿主的进程状态上。

### `factory_boot.c`：阶段和自检

`evl_early_init_factories()`：阶段置 `PREPARING`，调用 `evl_lkl_try_start()`（当前只打印嵌套 LKL 未启动，返回 `-ENOSYS`，不失败），再 `evl_reclaim_start()`、`evl_host_boot_start()`，然后登记 `early_factories[]`（只有 clock）。

`evl_late_init_factories()`：登记 control、thread、monitor、poll、xbuf、proxy、observable、random，以及按配置的 net、trace。然后 `evl_control_publish_factory()`、`evl_net_publish_factory()`（无网络配置时是空的弱符号），再 `evl_factory_self_check()`。自检成功才把阶段写成 `SEALED`。

自检临时注册工厂 `zztest`，用只含一个 `evl_element` 的 `zz_obj`：

| 步骤 | 断言 |
|---|---|
| `evl_dispose_element()` 连调两次 | `zz_dispose` 只跑一次 |
| 提交后 `evl_put_element()`，再 dispose 一次 | 析构仍只跑一次 |
| `evl_reclaim_force = true` 后 put | 析构在回收线程里完成，`evl_host_retire_waited` 仍为 0 |
| `evl_factory_snap_selftest()` | 奇数序号不覆盖旧文本 |
| public 对象 put 后 `flush_workqueue(system_wq)` | 析构已发生，且 `evl_host_retire_posts` 非 0 |
| 封存前查 xbuf | `evl_factory_clone_status()` 为 0 |
| 封存后 | 同一调用返回 `-EPERM` |

清理路径先 `flush_workqueue(system_wq)`，让已经排队的外壳拆除用到还在的 class，然后再 `class_destroy`。

## 3. 类型文件

这些文件的 `build` / 设备操作表没改。变的是采样从哪写、`show` 还读不读对象、容器用什么释放。

### `kernel/evl/control.c`

`state_show`、`abi_show`、`cpus_show`、`quota_period_show`、`tp_show` 都改成 `evl_host_show()`。`state_store()` 和 `quota_period_store()` 的函数体换成 `return -EROFS`。属性宏仍是 `DEVICE_ATTR_RW`，根用户打开写入口进得去，但不会调用 `start_services()` 或 `evl_set_quota_period()`。

`evl_control_start()` / `evl_control_stop()` 转调原来的静态函数。`evl_control_publish_factory()` 按原格式写入 abi、cpulist、时间分区个数、配额周期，并发布当前运行状态。`evl_publish_runstate()` 用原来的 `state_labels[]`。

### `kernel/evl/clock.c`

`gravity_show()` 改为 `evl_host_show(dev, EVL_XF_GRAVITY, buf)`。`gravity_store()` 改为 `return -EROFS`，宏仍是 `DEVICE_ATTR_RW`。解析 `i/k/u` 并调用 `evl_set_clock_gravity()` 的那段删了。

`evl_clock_publish()` 仍按 `"%Ldi %Ldk %Ldu\n"` 写三个补偿值。`set_coreclk_gravity()` 写完 `clock->gravity` 后调用它。工厂增加 `.sample = clock_sample`，创建核心时钟设备时写第一份。

### `kernel/evl/thread.c`

`state_show`、`sched_show`、`timeout_show`、`stats_show`、`observable_show` 改为 `evl_host_show()`。`pid_show`、`wchan_show` 和属性表项删了，`evl_thread_gate_wchan()` 一并删了。

`evl_thread_publish()` 在可信侧采样并发布五段文本。`evl_thread_gate_stats()` 去掉了对 `thread->stat.lastperiod` 的两处赋值，统计窗口只读已有基线。没开 `CONFIG_EVL_RUNSTATS` 时，`format_thread_stats()` 仍写入 `"0 0 0 0 0 0\n"`。工厂增加 `.sample = thread_sample`。用户态看到的 minor 仍来自 `e->slot`，这是 clone 路径写回的，不在本文件。

`thread_factory_dispose()` 里用户线程由 `kfree_rcu(thread, element.rcu)` 改为 `kfree(thread)`。

### `kernel/evl/xbuf.c`

`struct xbuf_ring` 增加 `owner`，两个环在 `xbuf_factory_build()` 里指回 xbuf。`tend_publish()` 在发布共享 `fill` 之后调用 `xbuf_publish()`。`xbuf_publish()` 用一次 `scnprintf` 写下四个数：`ibnd.t.fill`、`ibnd.bufsz`、`obnd.t.fill`、`obnd.bufsz`。没有 `export_id` 时直接返回，私有 xbuf 不会为了 sysfs 去写导出槽。

`rings_show()` 只调用 `evl_host_show()`。`xbuf_factory_dispose()` 改为 `kfree(xbuf)`。工厂增加 `.sample = xbuf_sample`。

### `kernel/evl/monitor.c`

`EVL_MONIOC_BIND` 写回用户态的 `eids.minor` 从 `element.minor` 改为 `element.slot`。

`state_show()` 和 `monitor_groups` 整段删除，工厂不再设置 `.attrs`。原先这段会查出锁主名字和 inband PID。`monitor_factory_dispose()` 改为 `kfree(mon)`。

### `kernel/evl/net/net.c`

四项属性都改成 `DEVICE_ATTR_RO`，`vlans_store`、`ipv4_solicit_timeout_store`、`ipv4_routes_store`、`ipv4_arp_store` 删除。

`vlans_show` 和 `ipv4_solicit_timeout_show` 走 `evl_host_show()`。`evl_net_publish_factory()` 把 `evl_net_show_vlans()` 的文本和 `evl_net_ipv4_solicit_timeout` 写进单例导出槽。`evl_net_init()` 成功返回前调用它。

`ipv4_routes_show` 和 `ipv4_arp_show` 仍直接读 `current->nsproxy->net_ns`，这是宿主自己的网络命名空间，不经过导出槽。写入口删除后，sysfs 不能再调用 `evl_net_ipv4_flush_routes()` 或 `evl_net_flush_arp()`。

### `kernel/evl/net/ethernet/input.c`

`evl_net_store_vlans()` 仍在，sysfs 已经不再调用它。位图替换成功后增加 `evl_net_publish_factory()`，让仍从内核里改 VLAN 过滤表的路径把新文本推进快照。

### `kernel/evl/sched/quota.c`

`evl_set_quota_period()` 在 `WRITE_ONCE(quota_period, period)` 之后调用 `evl_control_publish_factory()`。sysfs 写配额已经到不了这里；内核里其它调用者改周期时，宿主读到的仍是发布后的文本。

### `kernel/evl/observable.c`、`kernel/evl/proxy.c`

各自的 `factory_dispose` 把 `kfree_rcu(..., element.rcu)` 换成 `kfree(...)`。这两类没有自定义属性组，工厂表其余字段不动。

## 4. 和原 `factory.c` 的对应

| 原函数 | 现在 |
|---|---|
| `evl_init_element` / `evl_init_user_element` / `evl_destroy_element` | `factory_core.c`。名字改走有界拷贝，槽和代次在 `evl_factory_z` |
| `create_element_device` 里的名字哈希和 `mutex` | `evl_commit_element()` 扫 `slot[]` |
| `ioctl_clone_device` / `open_clone_device` | `factory_lkl.c`。工厂来自外壳，文件里存绑定 ID |
| `do_element_visibility` 的匿名文件和 `fd_install` | `evl_lkl_private_fd()` |
| `evl_open_element` / `evl_release_element` | `factory_lkl.c`。打开从外壳的 `export_id` 找对象 |
| `create_sys_device` / `evl_remove_element_device` | `evl_host_publish()` / `evl_host_retire()` |
| `__evl_put_element`、`factory_flusher`、`put_element_call` | `evl_dispose_element()` 和 `evl_reclaim`。cookie 不再是 element |
| `evl_early_init_factories` / `evl_late_init_factories` | `factory_boot.c`，末尾增加自检和封存 |
| `evl_get_element_by_dev` | 删除。属性读取走 `evl_host_show()` |

## 5. 读代码时容易看错的地方

绑定 ID 和导出 ID 不是一回事。绑定在文件打开期间扣引用；导出项只供宿主读文本。关掉宿主设备不会减 `boot_owner`，也不会调用 `fac->dispose()`。

`evl_host_retire()` 被收进 `reclaim_body()`，它只投递通知。`device_unregister()` 在 `shell_drop_work()`。回收线程不调用它。

`state`、`quota_period`、`gravity` 的属性模式仍是可写，拒绝发生在 `store()` 返回 `-EROFS`。net 四项是 `DEVICE_ATTR_RO`，写操作在 sysfs 层就被拒绝。

封存在 `evl_factory_self_check()` 成功返回前设置。晚初始化完成后，预建工厂的 clone ioctl 返回 `-EPERM`。这不是“只拒绝某一种类型”。

`evl_lkl_try_start()` 没有调用 `lkl_start_kernel()`。域内前端和宿主设备注册都还在这份内核里。分开的是数据结构：文件不持有 element 指针，外壳不持有 element 指针，析构不等待外壳释放。
