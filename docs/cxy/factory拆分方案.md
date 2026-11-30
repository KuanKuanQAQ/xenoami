# EVL factory 本体与 sysfs 拆分方案

## 第一部分　拆分思路

### 1. factory 管一个 element 的哪些事

factory 给各类型提供一套公共机制：登记工厂，给实例分配槽和名称，处理 clone、设备发布和文件绑定，在最后一次引用释放时协调清理。具体类型把公共头 `struct evl_element` 嵌在自己的对象里。拆分的目标是让这套公共生命周期在可信域 **Z** 内完成，由 LKL 提供域内 fd，由宿主 Linux 展示获准公开的设备和属性。[公共结构](linux-evl/include/evl/factory.h#L40) · [公共初始化](linux-evl/kernel/evl/factory.c#L70)

这条边界可以从一次 `clone` 看出来。当前 `ioctl_clone_device()` 调用该类型的 `fac->build()`。类型构造自己的容器，调用公共初始化函数，返回其中的 element。factory 随后按可见性发布该 element，并处理名称冲突、文件绑定和失败回滚。举例来说，注册 xbuf 设备时 factory 把 `fac->attrs` 挂到设备上，`rings` 的四个数字由 `xbuf.c` 的 `rings_show()` 读取并解释。同样，monitor 可以在自己的容器中初始化 mutex，其加解锁、等待与优先级继承属于 monitor 和同步子系统。[clone 分派](linux-evl/kernel/evl/factory.c#L607) · [xbuf 公共初始化](linux-evl/kernel/evl/xbuf.c#L669) · [rings 属性](linux-evl/kernel/evl/xbuf.c#L733) · [monitor 构造](linux-evl/kernel/evl/monitor.c#L1317) · [mutex 实现](linux-evl/kernel/evl/mutex.c#L400)

| 谁作决定 | 管理哪些内容 | 何时需要它 |
|---|---|---|
| 可信域中的 factory 本体 | 工厂登记与容量、element 身份和名称、可见性、绑定与引用、撤销和公共资源回收 | 从 clone 请求到最后一个在途引用退出 |
| 各 EVL 类型模块 | 类型容器、构造与清理回调、设备操作、属性的含义与取值 | factory 调用类型钩子，设备操作分派到对应模块，类型提供获准导出的属性数据 |
| 同一可信域内的 LKL | 自己的设备节点、VFS、打开文件、调用者的 fd 表和文件引用 | 域内应用使用 `open/ioctl/dup/close` 等文件接口 |
| 宿主 Linux | 自己的 class、device、cdev、sysfs、对外开放的宿主 fd，以及供工具读取的副本 | 明确导出的设备和诊断功能 |

把 fd 交给 LKL 可以保留 libevl 的函数签名和通常的文件用法。若直接去掉 fd，域内内核调用可以更简单，但应用要改用另一套句柄，还要重新定义复制、关闭和等待。这里选择前者。EVL 内核调用方直接使用受检对象操作，无须为自己打开设备。现有 `lklfuse` 可将镜像文件系统呈现给宿主，它启动独立的 LKL，其操作表也没有实现 EVL 需要的 ioctl 和 poll。宿主打开这种视图仍得到宿主 fd，因而域内设备访问不经过这条路径。[LKL 字符设备分派](linux/fs/char_dev.c#L373) · [libevl 创建约定](libevl/lib/sys.c#L267) · [lklfuse 操作与启动](linux/tools/lkl/lklfuse.c#L601)

### 2. 为什么 factory 和 sysfs 必须一起拆

今天，factory 同时登记可信对象并发布 Linux 设备。`create_element_device()` 把 element 指针交给 `create_sys_device()`，后者将其写入 `dev->driver_data` 并挂上该类型的属性组。读者执行 `cat` 时，宿主的 `show()` 可以通过这个指针取得真实对象、增加引用、取得调度锁。写 `control/state` 还可以启停服务。单改 fd 路径会完整保留这条宿主入口。[设备发布](linux-evl/kernel/evl/factory.c#L452) · [设备数据与属性组](linux-evl/kernel/evl/factory.c#L332) · [从设备取 element](linux-evl/include/evl/factory.h#L132)

因此需要分别决定三件事。**对象是否存在**由 EVL 的登记表决定。**谁能操作对象**由可信身份和绑定权限决定。**宿主能看到什么**由单独的导出策略决定。域内的具名公共对象可以只对域内公开；私有对象的名称也可能敏感，默认不在宿主创建设备目录、class 链接或 uevent。读取诊断状态的权限只涵盖已批准字段，不产生操作对象的权限。

这里的“宿主只读”指宿主读取一份已发布的状态副本。chmod、只读挂载或去掉 `store()` 可以收窄正常工具的接口，却不能约束共享地址空间内的宿主内核。当前 QEMU 已验证一条宿主 kthread 能承载无 MMU 的 LKL，在预留的 64 MB 内启动。该阶段可验证 fd 路由、引用配对和 sysfs 回调边界。要抵抗能写内核内存或停止承载线程的宿主，还需要可执行的内存访问控制、可信调度与时钟保障。预留内存与启动日志仅覆盖前一阶段。

### 3. 准备期、运行期和关闭期的约定

| 阶段 | 域内行为 | 宿主可以影响的范围 |
|---|---|---|
| 准备期 `PREPARING` | 可信引导者登记类型、预留资源、创建首批对象，并选定哪些名称、字段和操作可导出 | 可协助发布外壳；涉及预建对象的请求由 Z 复核阶段、身份和额度 |
| 封存后 `SEALED` | 继续访问已有对象。预建 factory 的 clone 入口在每次请求时检查阶段，包括封存前已打开的 clonefd | 可读获准快照，可操作另行授权的宿主设备。宿主删除文件、改名、停止代理或不确认通知，只影响宿主视图 |
| 关闭期 `STOPPING` | 停止受理新事务，撤销绑定并唤醒等待者。等在途操作、映射和异步活动退出后，由可信执行者回收 | 独立移除 device、sysfs 和 cdev。迟到的 close、属性读取和清理确认都只对应旧代次 |

预建对象由 Z 保留启动所有者引用（boot owner）。关闭最后一个文件结束的是这次文件绑定；可信关闭或获准撤销才结束对象本身的生命周期。封存限制的是预建 clone 通道。运行期内部服务如需分配资源，仍须通过其获准的可信接口和预算。

对应到现有启动顺序，EVL 可以在 LKL 启动前登记可信工厂和内置时钟。等已有的 `lkl_start_kernel("mem=64M")` 成功返回，再在**这一个 LKL 实例**内注册设备前端、建立所需节点，完成域内预建与自检后才封存。若 LKL 启动或设备注册失败，记录哪项服务不可用，沿用宿主继续启动的行为。任何需要 LKL fd 的服务都不能在这时自动改用同名宿主设备。

## 第二部分　实施细节

### 4. factory 本体如何拆

| 现有职责与代码 | 可信侧改动 | 宿主侧改动 |
|---|---|---|
| `evl_factory`、early/late 初始化、`create_factory()` | 工厂核心登记可信类型、构造和销毁方法、实例容量。先建立表和回收执行者，再登记 early clock 和获准的 late 类型。封存后类型表固定 | 建立独立 class、设备号、cdev、名称哈希和 Linux 权限。动态注册的宿主工厂只增加宿主能力 |
| `evl_init_element()`、`evl_init_user_element()`、`evl_destroy_element()` | 从可信池取得实例槽、名称、命名空间节点及所有者记录。保留类型容器的分配契约。公共头嵌在 monitor 等大对象中，由原存储所有者释放整个容器 | 独立分配设备 minor、显示名及设备外壳。宿主的 minor、UID/GID、同名目录均不能充当可信身份 |
| `ioctl_clone_device()`、`create_element_device()`、`do_element_visibility()` | 在可信准备事务内构造、提交或回滚。分别决定域内公开、宿主可枚举、可读属性和可操作设备 | 按事务准备自己一侧的名称、节点或匿名文件。宿主侧如果只获准展示，可以只建 sysfs 设备外壳 |
| `open_clone_device()`、`evl_open_element()`、bind/unbind、`evl_release_element()` | 按绑定类型、会话、权限、代次及对象状态检查每次访问。调用期间取得短时引用（pin） | `file->private_data` 只存本地文件上下文和数值绑定 ID。宿主 open/close 只能建立或核销属于该通道的外部绑定 |
| `__evl_put_element()`、irq_work、flusher、类型 `dispose()` | 最后一个在途 pin 退出时只更新私有账本，按需排入预留回收队列。可信管理线程执行类型清理、公共销毁及存储归还 | 宿主 worker 仅注销外壳、等待本地读者并归还 Linux 内存。Linux RCU 或通知 ACK 只推进本地清理 |
| `create_sys_device()`、`factory_type_devnode()`、属性组、`evl_hide_element()` | factory 登记可导出的对象、字段和代次。类型模块按获准字段生成有界快照 | 宿主 factory 适配层注册和撤下设备及属性组。各类型的宿主 `show()` 格式化副本，获准的本地 `store()` 由对应模块执行。设备私有数据只指向宿主外壳 |

建议把核心、准备期入口、宿主适配分别落在 `factory_core.c`、`factory_boot.c`、`factory_linux.c`，把域内字符设备适配编入 LKL。Z 保存三张不同的表：对象表管身份和状态，导出表管宿主可见范围，绑定表管一次打开取得的操作权限。对象、导出、绑定分别使用带代次的 ID。宿主协议只传固定宽度数值及有界载荷，两侧不传 element、device、file 或函数指针。宿主可写输入区、Z 发布的输出区、Z 私有账本分别占页，Z 只依赖私有账本授权与计数。[现有公共结构](linux-evl/include/evl/factory.h#L40) · [原函数逐项落点](factory-本体切分实施方案.md#8-原-36-个函数逐项落点) · [页级分离设计](factory-页级安全分离方案.md)

### 5. 从 clone 到最后一次引用释放

1. **准备与构造。** 域内应用打开 LKL 的 `/dev/evl/<类型>/clone`。factory 根据已登记的类型检查准备阶段、权限、名称和容量，并开始创建事务。类型适配层按本类型的 ABI 有界复制和校验属性。若属性里还含 fd，由该适配层用同一调用者的 LKL 文件表解析。类型构造者取得容器，调用公共 element 初始化，返回已准备的 element。提交前实例仍不可查。
2. **提交。** 私有文件对象由 LKL 预留 fd 和匿名文件，将可信绑定放入文件上下文，并回写 `clone.efd` 等结果。Z 提交成功后，LKL 安装已预留的 fd 并向应用返回成功。具名公共对象提交后由应用另行打开。owned 对象保留其所有者归属和无对象 fd 的约定。提交前失败按相反顺序撤销预留，每一项只归还一次。可选的宿主诊断发布失败时，不撤销已经提交的域内对象。
3. **使用已打开的文件。** LKL 查调用者的 fd 表并取得文件引用。`fcntl`、`dup` 和 `close` 走同一 LKL 后端。普通或 OOB 设备请求先校验文件绑定的类型、权限、代次和存活状态，取得短时引用后分派给类型操作，调用结束释放引用。factory 对这个交接负责，各类型定义其命令语义。libevl 经 `prctl(PR_OOB_SYSCALL, …)` 发出的请求也须路由到域内。[libevl 的 OOB 入口](libevl/lib/syscall.c#L20) · [创建后的 fd 操作](libevl/lib/sys.c#L354)
4. **关闭与撤销。** `dup` 共享打开文件，最后一个文件引用释放时只核销一次绑定。独立 open 各有自己的绑定。Z 撤销时先令对象进入退役、拒绝新 pin，使等待者退出并使旧绑定失效。待 owner、pin、映射和异步活动清零，再依次清理类型资源、公共 element 资源及类型容器，最后才推进代次、复用槽。宿主代理失联也须能在域内走完此流程。

宿主确需操作某个导出设备时，使用自己的 fd。宿主外壳通过有界消息取得外部绑定，Z 只授予预登记操作并逐次检查。宿主文件关闭不降低 boot owner。宿主的 sysfs 读取更简单：它直接读取本地快照，连操作绑定也不必建立。

域内若要做诊断，可从受检对象接口查询可信状态。只有在域内诊断工具必须沿用 sysfs 路径时，才需要在 LKL 内另建对应属性，并按域内调用者权限提供数据。宿主目录的挂载状态、缓存内容与采样时效都不参与域内判断。

### 6. factory 实际注册的 sysfs 树

当前 Linux 由 `create_factory()` 选 class 和初始设备名，`create_sys_device()` 将 `fac->attrs` 挂到设备上。下表用现有工具实际访问的 `/sys/devices/virtual` 为根。`/sys/class/<class>/<设备>` 是另一条访问同一设备的路径。两条路径必须执行相同的导出策略。[工厂注册](linux-evl/kernel/evl/factory.c#L748) · [evl 工具的路径根](libevl/utils/evl.c#L131) · [Linux sysfs 文档](https://docs.kernel.org/filesystems/sysfs.html)

| 设备形态 | 现有路径与作用 | 拆分后的发布规则 |
|---|---|---|
| 单例 | `evl/control/`、`evl/poll/`、`evl/random/`，按配置还有 `evl/net/`、`evl/trace/`。单例直接使用自己的设备操作 | 保留获准的宿主路径。control、net 有 EVL 属性组。poll、random、trace 在 factory 注册时没有自定义属性组 |
| 可克隆类型 | `thread/clone`、`monitor/clone`、`xbuf/clone`、`proxy/clone`、`observable/clone`，以及各自的 `<类型>/<实例名>/` | clone 设备只表示创建入口。现代码给 clone 也挂类型属性组，但此时传入的 drvdata 为 NULL。目标将 clone 和实例分组，只有获准导出的实例才挂实例属性。proxy 和 observable 当前没有自定义组 |
| 核心登记的时钟 | `clock/<时钟名>/`，如 `clock/monotonic/gravity`。clock 工厂按类型建 class，时钟由核心登记 | 逐个导出获准的时钟。沿用 clock 实例目录，不新增 `clock/clone` |
| 设备模型通用项 | 注册设备后可出现 `uevent`、`subsystem` 等，具有有效主设备号时还可能有 `dev` 及 `/sys/dev/char` 链接 | 由宿主维护。批准导出之前不能注册会泄露名称的设备。仅做状态展示的外壳可使用无主设备号的 device，避免附带可打开的字符设备 |

当前公共实例有 cdev。私有用户实例可以返回匿名 fd，私有的 core/owned 实例还可跳过匿名文件，但进入 `create_element_device()` 的这些实例仍会注册 Linux device。这解释了为什么隐藏 `/dev` 节点后，还要检查 sysfs 目录、class 链接和设备事件。[可见性分支](linux-evl/kernel/evl/factory.c#L369) · [注册实例设备](linux-evl/kernel/evl/factory.c#L486) · [Linux 设备通用属性](linux-evl/drivers/base/core.c#L3641)

### 7. 六个自定义属性组逐项处理

下表列出 factory 在发布设备时挂载的六组属性。配置全开时共有 **19 个属性项**，其中 7 项当前支持写入。RO、RW 是现有模式。属性由路径所属的 control、clock、thread、monitor、xbuf 或 net 模块定义和取值。factory 本体负责把正确的一组挂到正确的设备上，按导出策略控制可见范围，并在撤销时下线。最后一列给出各属性接入宿主时要满足的条件。

| 当前属性 | 当前读写内容 | 目标宿主行为 |
|---|---|---|
| `evl/control/state` · RW | 读核心运行状态；写 `start`、`stop` 启停服务 | 沿用状态文本，只读。启停经可信生命周期入口。与 factory 的 PREPARING/SEALED 阶段分别记录 |
| `evl/control/abi` · RO | EVL ABI 级别 | 发布确实适用于该接口的版本常量。若宿主适配不兼容，单独标识其版本 |
| `evl/control/cpus` · RO | OOB CPU 列表 | 发布获准的 CPU 列表副本，保留 cpulist 格式。此值不证明整颗 CPU 已交接 |
| `evl/control/quota_period` · RW | 配额周期，单位 ns。写值受单调时钟 user gravity 下限约束 | 启用 `CONFIG_EVL_SCHED_QUOTA` 才出现。保留读值，变更在可信侧校验范围并提交 |
| `evl/control/tp` · RO | 编译配置的时间分区数 | 启用 `CONFIG_EVL_SCHED_TP` 才发布该常量 |
| `clock/<名>/gravity` · RW | 时钟针对 IRQ、kernel、user 三类定时器的补偿值，单位 ns | 保留三个值和 `i/k/u` 后缀。可信校准在域内按时钟执行，宿主只见已提交值 |
| `thread/<名>/state` · RO | 线程状态位 | 对获准线程导出允许公开的位，保留十六进制格式 |
| `thread/<名>/sched` · RO | CPU、基础及当前优先级、调度类和类专属信息 | 可信侧在适当同步点采样获准字段，宿主按原顺序排版。未批准该类扩展时隐藏相应详情 |
| `thread/<名>/timeout` · RO | 当前线程超时值，单位 ns | 发布带采样时刻的值。旧文件继续输出 ns，不在 `cat` 时进入调度器 |
| `thread/<名>/stats` · RO | 计数、执行时间、区间使用率。启用 RUNSTATS 时，读取还会更新 `stat.lastperiod`；关闭时原代码输出六个零 | 由可信采样器独立维护导出基线，宿主输出六列副本。重复读不改变可信统计周期。保留关闭统计时的格式 |
| `thread/<名>/pid` · RO | 与该 EVL 线程关联的 inband PID | 仅为确有且获准公开宿主映射的线程输出原 PID。纯域内线程默认不导出该字段，不能把承载线程 PID 冒充每个任务的 PID |
| `thread/<名>/observable` · RO | 线程是否可观察 | 导出允许公开的布尔值。读取不建立订阅 |
| `thread/<名>/wchan` · RO | 经宿主权限检查后持线程锁读取等待通道名 | 默认隐藏。单独获准时仅发布有界、脱敏的等待类名；宿主读取不加可信调度锁 |
| `monitor/<名>/state` · RO | MASK、COUNT 或 GATED 事件状态；gate 会查锁主并展示名称、PID、ceiling 和嵌套深度 | 按 monitor 类型生成快照，锁主标识还需单独批准。若旧格式需要不可公开的标识，隐藏该属性，避免伪造“无锁主” |
| `xbuf/<名>/rings` · RO | inband、out-of-band 两个方向的已用长度与容量，共四列 | 按原顺序输出四个有界数值，保持同次采样的一致性，只发布水位 |
| `evl/net/vlans` · RW | VLAN 过滤集合，写入替换位图并检查保留 VID | 宿主自有网络可保持原读写。划给域内的设备由其可信网络配置控制 |
| `evl/net/ipv4_solicit_timeout` · RW | 地址解析等待时间，单位秒，原代码要求正值 | 保留宿主网络的正值配置，给域内网络独立的参数与范围 |
| `evl/net/ipv4_routes` · RW | 读当前宿主 netns 的路由，写入会清空其 EVL 路由 | 保留宿主自有 netns 的语义。不得让此写操作触及域内路由 |
| `evl/net/ipv4_arp` · RW | 读当前宿主 netns 的 ARP，写入会清空对应缓存 | 同样只作用于宿主自有缓存。未完成两侧状态拆分时撤下写入口 |

四项 net 属性随 `CONFIG_EVL_NET` 出现。VLAN 位图与解析超时当前是共享的全局状态，路由与 ARP 回调则取当前调用者的宿主 netns。迁移中如仍共用全局变量或表，四项一律先关闭影响可信网络的宿主写入。新增类型默认只登记经过审查的属性，避免自动继承原类型的整组回调。[control](linux-evl/kernel/evl/control.c#L446) · [clock](linux-evl/kernel/evl/clock.c#L949) · [thread](linux-evl/kernel/evl/thread.c#L2674) · [monitor](linux-evl/kernel/evl/monitor.c#L1405) · [xbuf](linux-evl/kernel/evl/xbuf.c#L733) · [net](linux-evl/kernel/evl/net/net.c#L177) · [VLAN 位图](linux-evl/kernel/evl/net/ethernet/input.c#L228)

### 8. sysfs 快照的发布、读取和撤下

1. **选择字段。** 工厂按类型登记可导出字段、字段宽度和最大记录数。一次导出另配公开名称、字段掩码、代次和可见范围。同一类型下的两个实例可以有不同的导出范围。例如，宿主能枚举某个线程时，仍须按该实例的字段掩码决定是否发布等待通道。宿主设备的 drvdata 只指向本地外壳。
2. **生成和传送。** 常量启动时发布，运行状态在变更或定期采样时发布。对应类型的提供者在自己的同步点采样，返回获准字段。公共发布代码检查字段范围和记录长度，给这份数据附上导出 ID、代次、序号、采样时刻和字段有效位。输出槽采用单写者序列计数协议，写者先标记写入中，经写屏障更新载荷，再发布已完成的偶数序号。宿主按对应读屏障在复制前后检查序号，只有两次相同且为偶数才接受记录。遇到并发覆盖则保留上一份完整样本。只用更新的同代次样本替换本地副本。有界队列满时合并或丢弃旧采样，保留失效记录的独立额度。消费方停读不能阻塞可信操作。
3. **读一个文件。** 宿主 `show()` 只取本地外壳引用，检查当前代次和字段有效位，用 `sysfs_emit()` 格式化一份完整副本。初始化尚无样本可返回 `-EAGAIN`，已撤下的旧外壳可返回 `-ENODEV`。动态值代表最近一次获准采样；有跨字段一致性要求的工具使用同一份快照。旧属性保留相应数字或文本格式，不在数值末尾追加时间戳。
4. **写一个文件。** 首版对可信控制项注册 RO 属性组，`store()` 不进入 Z。管理员需在域内执行获准的启停、时钟校准与调度配置。宿主自有 net 属性可保留独立的本地 `store()`。将来若明确开放跨域管理，应逐条规定命令、有效阶段、权限、参数上限及重复请求语义，由 Z 复核后才执行。
5. **撤下和复用。** Z 先使导出代次失效、停止新操作，再通知宿主下线。宿主收到后标记外壳失效、撤下属性及目录，待本地 sysfs 回调退出后释放外壳。旧文件、迟到通知、同名新对象一律按代次区分。代理失联时宿主可能继续展示它已拿到的旧数据，不能承诺收回已公开信息。域内授权立即服从 Z 的撤销，回收进度独立于宿主是否更新显示。

现有工具可以直接用来验收兼容性。`evl ps` 扫描 `/sys/devices/virtual/thread` 并按原格式解析字段，需测试隐藏 `pid/wchan` 或线程在遍历中消失时的输出，对缺失字段明确显示不可用。`latmus` 使用 `control/cpus` 和 `clock/monotonic/gravity`。`evl start/stop` 当前直接写 `control/state`，切换为只读后须明确报告权限变化或改用可信管理工具。`evl net` 的 VLAN 写入只对宿主自有网络有效。[线程枚举](libevl/utils/evl-ps.c#L213) · [时钟诊断](libevl/latmus/stats.c#L153) · [启动工具](libevl/utils/evl-start#L23) · [停止工具](libevl/utils/evl-stop#L23) · [网络工具](libevl/utils/evl-net.c#L291)

### 9. 实施顺序与验收

| 里程碑 | 实现与验收条件 |
|---|---|
| 1　拆出 factory 核心 | 实现可信的类型登记、实例表、准备事务、boot owner、pin、回收队列。对 early/late 初始化和逐步构造注入失败，按同一所有者逆序归还。重复 abort、最后一次 put 和停用类型均不重放析构。检查核心调用闭包与页来源 |
| 2　跑通一个域内 fd | 选一个已登记的可克隆类型，只用它的构造与清理回调。在宿主没有可用的 `/dev/evl` 时，从 LKL clone 私有实例。验证封存后原 fd 可用、旧 clonefd 再创建被拒，`dup` 后关闭原 fd 仍能对副本执行 `fcntl`，最后一个文件引用退出只核销一次绑定。另在准备期预建具名公共实例，封存后按名 open 验证绑定指向同一代次。追踪查表和 fd 安装均发生在 LKL |
| 3　接上最小 sysfs 视图 | 先发布单例的 `control/abi` 和一个获准的实例属性，例如 `xbuf/<名>/rings`。核对实例目录、属性组及文本与类型提供的快照一致，clone 节点没有实例属性。私有且未导出的对象在设备树、class、字符设备链接及事件中均不可见。重复读取、停代理、填满输出区均不增加 element 引用，也不妨碍回收 |
| 4　覆盖全部属性并验证兼容 | 逐项比对第 7 节的名称、模式、文本格式和配置开关。重点验证读 `stats` 不推动基线、读 `wchan` 不取得可信锁、宿主写控制项不能改变 Z、宿主清路由和 ARP 不影响域内。用现有工具回归 |
| 5　验证撤销与资源上限 | 并发读取、close、撤销和同名重建，覆盖旧文件及迟到快照。宿主停止处理回收通知后，Z 仍能完成回收。分别记录无宿主读者与高频读者时的绑定查询时延、可信退役队列峰值、回收完成时间和属性发布成本。隔离机制到位后再验证物理页写权限和承载调度保障 |

工时按职责分列。factory 本体计入公共对象表、创建事务、LKL 文件绑定、宿主设备注册与撤下，以及共用的 sysfs 导出机制。六个类型分别估算属性采样、文本兼容和工具回归。此前的 4–8 人周包含具体服务的运行期联调，不能直接作为 factory 本体的估算。当前 QEMU 已验证 LKL 启动，上表各项仍待实施验收。[各类型的设备接口分工](factory-接口切分方案.md#3-按工厂与操作完成归属)
