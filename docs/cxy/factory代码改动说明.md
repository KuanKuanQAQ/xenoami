# factory 代码改动说明

> 对照实现：`lkl`、`linux-evl`、`libevl` 三个子仓库。原 `kernel/evl/factory.c`（969 行）已删除，现由五份新文件（`factory_core.c`、`factory_boot.c`、`factory_lkl.c`、`factory_linux.c`、`factory_rofs.c`）配合 `lkl/arch/lkl/kernel/evl_vfs.c` 接替，实现“LKL 权威 `/dev/evl` + 域内标签 fd + 宿主只读镜像 `evl_rofs`”。

读代码时先看这条链，再进单个文件：

```
用户态可信路径（libevl）:
  lkl_open("/dev/evl/<type>/clone") -> prctl(PR_OOB_SYSCALL, sys_evl_lkl_open)
    evl_lkl_sys_open                factory_lkl.c
      evl_lkl_exec_in_host0         lkl_host.c   切入 evl-lkl-boot 64KB OOB 栈
        lkl_evl_fd_open             evl_vfs.c    在进程专属 LKL files_struct 中打开节点
      返回带 EVL_LKL_FD_TAG (1<<29) 的域内 fd

  lkl_ioctl(efd, EVL_IOC_CLONE)     factory_lkl.c
    ioctl_clone_device
      fac->build                    各类型，仍负责自己的容器
      evl_lkl_finish
        evl_commit_element          factory_core.c   名字进入对象表，状态改为 LIVE
        evl_lkl_publish_element     factory_lkl.c    public 对象写入 LKL /dev/evl 并同步 evl_rofs
        evl_host_publish            factory_linux.c  仅建 sysfs 快照外壳（devt=0，无宿主 cdev）
        evl_lkl_private_fd          私有实例在 LKL files_struct 安装匿名 fd
        fac->sample                 类型把文本写入导出槽
      evl_bind_file                 文件里只留下 bind_id / bind_gen

宿主不可信路径:
  open("/dev/evl/...", O_RDONLY)    factory_rofs.c   devtmpfs S_AUTOMOUNT 自动挂载只读 evl_rofs
    写打开 / unlink / mkdir / mmap / EVL_IOC_CLONE / 变更 ioctl -> 一律 -EROFS
    白名单 GET_* 查询与公开可读流 -> 经导出槽查找并只读访问
  cat /sys/... 属性
    evl_host_show                   只读外壳上的 export_id，再拷快照文本

最后一次 evl_put_element
  evl_dispose_element
    普通上下文：当场 evl_lkl_retire_element + evl_host_retire + fac->dispose
    oob / 关中断 / workqueue：只挂 reclaim_list，回收线程再做同样步骤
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

## 2. 五个新文件与 LKL VFS 适配

`kernel/evl/Makefile` 用下面五项替换 `factory.o`：

```
factory_core.o factory_boot.o factory_lkl.o factory_linux.o factory_rofs.o
```

同时在 `lkl` 子仓库新增 `arch/lkl/include/asm/evl_vfs.h` 与 `arch/lkl/kernel/evl_vfs.c`，并在 `arch/lkl/Makefile` 的 `LKL_ENTRY_POINTS` 中导出 12 个 `lkl_evl_*` 接口，打包进 `linux-evl/kernel/evl/lkl_blob.o_shipped`。

`kernel/evl/factory_internal.h` 给这五份文件共用。核心结构：

- `evl_factory_z`：每工厂一块。`slot_map` / `slot[]` / `gen[]` 是对象表，`lkl_minor` / `lkl_node_id` / `lkl_relpath` 记录 LKL VFS 节点，`rofs_id` 记录 `evl_rofs` 镜像节点，`export_id` 给单例工厂用。已移除宿主 `host_minor` 字符设备号位图。
- `evl_export`：固定 256 项。`snap` 是序号加 8 段文本。`shell` 指向宿主 sysfs 外壳，element 里不放这个指针。`retire_call` 的 cookie 是外壳，不是 element。
- `evl_host_shell`：单独分配，仅含 `struct device`（`devt = 0`，不再包含 `cdev`）。`drop_work` 在私有工作队列 `evl_shell_wq` 上拆 sysfs 设备，`rcu` 用于延迟释放外壳。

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

### `factory_linux.c`：宿主 sysfs 外壳（无 cdev）

`evl_host_boot_start()` 创建 class `evl`、私有拆壳工作队列 `evl_shell_wq` 并初始化 `evl_rofs`。已彻底移除 `alloc_chrdev_region()` 和 `cdev_add()`：所有宿主 `device` 的 `devt` 均为 `0`，只用于暴露 `/sys/devices/virtual/...` 只读快照，不再在宿主 `devtmpfs` 创建任何字符设备节点。

`evl_host_publish()` 只给 public 或 core 对象建 sysfs 外壳，私有用户对象直接返回 0。`evl_host_retire()` 用 `xchg` 拿走 `export->shell` 后通过 `evl_inband_notify_post()` 调度 `shell_drop_work()` 在 `evl_shell_wq` 上 `device_unregister` 并 `kfree_rcu`。

### `factory_rofs.c`：宿主只读 `/dev/evl` 镜像文件系统

注册 `evl_rofs`（超块强置 `SB_RDONLY | SB_NOEXEC | SB_NOSUID`，关闭 `FS_USERNS_MOUNT`），并在 `devtmpfs` 根下创建 `evl` 目录，设置 `S_AUTOMOUNT`、`DCACHE_NEED_AUTOMOUNT` 与常驻缓存的 `evl_rofs_automount_dops`（`evl_rofs_d_automount` 返回 `mnt_flags |= MNT_READONLY | MNT_NOEXEC | MNT_NOSUID` 且引用计数 ≥ 2 的挂载点；`evl_rofs_cleanup()` 会还原 `d_op` 并清除 `S_AUTOMOUNT`），用户访问 `/dev/evl` 时自动挂载。

目录与节点表动态反映 LKL `/dev/evl` 中的公开节点（`evl_rofs_publish_node` / `evl_rofs_unpublish_node` + `d_revalidate`），私有元素绝不发布到镜像中。所有非只读打开（`FMODE_WRITE` / `O_WRONLY` / `O_RDWR` / `O_CREAT` / `O_TRUNC` / `O_APPEND`）即使 `root` 持有 `CAP_DAC_OVERRIDE` 也一律 `-EROFS`；`.write = NULL`、`.mmap = NULL`、`EVL_IOC_CLONE` 与变更型 ioctl 返回 `-EROFS`；仅放行公共可读流（`read`/`poll`，且 `poll` 屏蔽 `EPOLLOUT | EPOLLWRNORM | EPOLLWRBAND`）与白名单只读查询 ioctl（其中 `EVL_CTLIOC_SCHEDCTL` 走 `evl_control_schedctl_ro()` 单次拷贝用户态参数杜绝 TOCTOU）。`evl_rofs_open()` 不长期 pin `evl_element` 也不占可信 `bindings[]` 槽：`read`/`ioctl` 仅在单次系统调用内经加锁的 `evl_export_element()` 临时绑定，`poll` 仅按需懒绑定且受全局上限 `EVL_ROFS_MAX_POLL_PINS`（128）约束。

### `factory_lkl.c`：LKL VFS 权威节点与域内 fd 表

彻底移除宿主 `fd_install()`，并让 `kernel/evl/file.c` 中的 `evl_get_file()` 移除宿主 `CLASS(fd, f)`（`fdget`），统一通过 `evl_is_lkl_fd()` 严格校验 `EVL_LKL_FD_TAG`（`1 << 29`，同时拒绝第 30 位伪造与越界槽号）并走 `evl_lkl_get_file()` 在 EVL 私有堆完成 O(1) OOB 安全查找：

1. **每进程独立 fd 表与 `fork()` 语义**：在 `struct oob_mm_state` 中增加 `struct evl_lkl_proc_files *lkl_pfiles`，每个进程首次调用 `lkl_open` 或安装匿名 fd 时经 `evl_lkl_exec_in_host0()` 在 LKL 内分配独立 `struct files_struct`（位于 `EVL_MEM_LKL_RAM`）；进程退出时由 `evl_flush_oob_mm()` 自动调用 `evl_lkl_cleanup_proc_files()` 关闭全部 LKL fd 并释放。`fork()` 新建 `mm` 会将 `lkl_pfiles` 清零，子进程不继承父进程的 LKL fd，残留的父进程 tagged fd 在子进程内一律返回 `-EBADF`。
2. **8 个域内系统调用**：在 `include/uapi/evl/syscall-abi.h` 与 `kernel/evl/syscall.c` 新增 `sys_evl_lkl_open`（5）至 `sys_evl_lkl_mmap`（12，校验 `ctlfd` 具备 `FMODE_READ | FMODE_WRITE`）；在 `do_oob_syscall()` 中优先传播 `force_inband_call`，使尚未 `evl_attach_self()` 的线程也能调用 `lkl_open`；在 `do_inband_syscall()` 中对带合法 `EVL_LKL_FD_TAG` 的原生 fd 系统调用透明路由（其中 `dup2` 要求目标 `newfd` 也带合法 tag 且失败时保留原活槽，`dup3(fd, fd, flags)` 按规范返回 `-EINVAL`）。
3. **匿名域内 fd 失败契约**：`evl_lkl_install_anon_file()` 统一取代私有元素、`clock.c`（`new_timerfd`）和 `net/dev.c`（`dev_allocfd`）对宿主 `anon_inode_getfd` 的依赖，并保证失败返回 `< 0` 时绝不调用 `fops->release` 且自动回滚 `evl_open_file`/`evl_bind_file`，由调用方统一负责自身对象释放。
4. **O(1) 位图管理与无死锁/无串扰释放**：`lkl_nodes` 与 `df_table` 均改用位图 O(1) 分配、`evl_element.lkl_node_id` 实现 O(1) 回收；LKL 内 `evl_vfs.c` 同步刷新延迟 `fput`，回调 `evl_lkl_on_file_release()` 在 OOB 持锁下入队，随后由 `evl_lkl_exec_in_host0_collect()` 在释放 `lkl_exec_mutex` 前交回本次调用者的局部链表，再通过 `df->refs`（`refcount_t`）递减释放，既避免跨进程串扰，也避免阻塞 `lkl_read()` 期间调用 `lkl_close()` 陷入不可中断 `D` 状态。封存后 `evl_bind_file()` 不再回退至宿主 `kzalloc`。

### `factory_boot.c`：启动衔接、8 项自检与封存

移除旧的 `-ENOSYS` 占位函数 `evl_lkl_try_start()`，拆分启动期为两段以解决 `thread` 工厂与 LKL 线程池的双向依赖：

1. `evl_late_init_factories()`：注册全部预建工厂（含 `thread`）并发布初始 sysfs 快照，**不封存**；
2. `evl_lkl_init()`：启动 LKL 并在 `lkl_start_kernel()` 完成后立即调用 `lkl_evl_vfs_init(evl_lkl_on_file_release)` 初始化 LKL `/dev/evl`；
3. `evl_factory_complete_lkl_boot()`：将所有已注册工厂与核心公开元素（如 `clock/monotonic`、`clock/realtime`、`evl-lkl-*`）补建到 LKL `/dev/evl` 与 `evl_rofs` 镜像，运行 8 项 `evl_factory_self_check()`（`abort`、`put`、`reclaim`、`snap`、`lkl-vfs`、`dup`、`rofs`、`seal`），全部通过后置 `EVL_STAGE_SEALED`。

封存策略：`EVL_STAGE_SEALED` 禁止动态调用 `evl_create_factory()`（`-EPERM`）与宿主侧 `clone`（`-EROFS`），但允许运行期可信域通过 LKL fd（`/dev/evl/<type>/clone`）正常克隆与管理实时对象。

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

封存在 `evl_factory_complete_lkl_boot()` 通过 8 项自检后设置。封存后禁止动态新增工厂（`-EPERM`）与通过宿主 `/dev/evl` 执行 `clone`（`-EROFS`），但可信域通过 LKL fd 访问 `/dev/evl/<type>/clone` 仍可正常创建运行期实例。

LKL VFS 与 `evl_rofs` 已完全闭合：`evl_lkl_try_start()` 占位已移除，`file.o` / `factory_lkl.o` / `factory_linux.o` 中不再有任何宿主 `fd_install` / `fdget` / `alloc_chrdev_region` / `cdev_add` 调用。`libevl` 同步在 `include/evl/syscall.h`、`lib/syscall.c`、`lib/sys.c`、`lib/thread.c`、`lib/clock.c`、`lib/timer.c`、`lib/sem.c`、`lib/mutex.c`、`lib/event.c`、`lib/flags.c`、`lib/observable.c`、`lib/tracing.c`、`lib/net.c` 完成全链路 `lkl_*` 适配，并经 QEMU + BusyBox 实机双模式验证通过。
