// SPDX-License-Identifier: GPL-2.0-only
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/if_arp.h>
#include <linux/if_ether.h>
#include <linux/unaligned.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/netdevice.h>
#include <linux/poll.h>
#include <linux/rtnetlink.h>
#include <linux/sched/signal.h>
#include <linux/skbuff.h>
#include <linux/uaccess.h>
#include <linux/wait.h>
#include <linux/wwan.h>

struct bridge {
	struct device *parent;
	struct wwan_port *port;
	struct sk_buff_head requests;
	wait_queue_head_t wait;
	atomic_t opened;
};

static struct bridge bridge;
static bool data_port;
module_param(data_port, bool, 0444);
MODULE_PARM_DESC(data_port, "Create experimental userspace raw IP port");
static unsigned int interface_number = 4;
module_param(interface_number, uint, 0444);
MODULE_PARM_DESC(interface_number, "USB AT interface number represented by the QMI endpoint");

static struct net_device *data_netdev;
static struct sk_buff_head data_packets;
static DECLARE_WAIT_QUEUE_HEAD(data_wait);
static atomic_t data_opened = ATOMIC_INIT(0);
static atomic_t data_aggregation = ATOMIC_INIT(0);
static DEFINE_MUTEX(data_mode_lock);
static struct net_device *mux_devices[255];

struct mux_priv {
	u8 id;
};

static netdev_tx_t data_net_xmit(struct sk_buff *skb, struct net_device *dev);

static netdev_tx_t mux_xmit(struct sk_buff *skb, struct net_device *dev)
{
	struct mux_priv *priv = netdev_priv(dev);
	u16 len = skb->len;
	u8 *header;

	if (skb_cow_head(skb, 4)) {
		dev->stats.tx_dropped++;
		dev_kfree_skb_any(skb);
		return NETDEV_TX_OK;
	}
	header = skb_push(skb, 4);
	header[0] = 0;
	header[1] = priv->id;
	put_unaligned_be16(len, header + 2);
	return data_net_xmit(skb, dev);
}

static const struct net_device_ops mux_net_ops = {
	.ndo_start_xmit = mux_xmit,
};

static void mux_setup(struct net_device *dev)
{
	dev->netdev_ops = &mux_net_ops;
	dev->type = ARPHRD_NONE;
	dev->flags = IFF_POINTOPOINT | IFF_NOARP;
	dev->mtu = 1400;
	dev->min_mtu = 576;
	dev->max_mtu = 1500;
	dev->addr_len = 0;
	dev->needs_free_netdev = true;
	netif_carrier_off(dev);
}

static ssize_t raw_ip_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "Y\n");
}

static ssize_t raw_ip_store(struct device *dev, struct device_attribute *attr,
			    const char *buf, size_t len)
{
	bool value;

	if (kstrtobool(buf, &value) || !value)
		return -EINVAL;
	return len;
}

static ssize_t aggregation_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return sysfs_emit(buf, "%d\n", atomic_read(&data_aggregation));
}

static ssize_t aggregation_store(struct device *dev, struct device_attribute *attr,
				 const char *buf, size_t len)
{
	unsigned int value;
	int id, err = len;

	if (kstrtouint(buf, 0, &value) || (value != 0 && value != 5))
		return -EINVAL;
	if (!rtnl_trylock())
		return restart_syscall();
	mutex_lock(&data_mode_lock);
	if (value == atomic_read(&data_aggregation))
		goto out;
	if (atomic_read(&data_opened)) {
		err = -EBUSY;
		goto out;
	}
	for (id = 1; id < 255; id++) {
		if (mux_devices[id]) {
			err = -EBUSY;
			goto out;
		}
	}
	atomic_set(&data_aggregation, value);
out:
	mutex_unlock(&data_mode_lock);
	rtnl_unlock();
	return err;
}

static ssize_t add_mux_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	struct net_device *upper;
	struct list_head *iter;
	ssize_t count = 0;

	rcu_read_lock();
	netdev_for_each_upper_dev_rcu(to_net_dev(dev), upper, iter) {
		struct mux_priv *priv = netdev_priv(upper);

		count += sysfs_emit_at(buf, count, "0x%02x\n", priv->id);
	}
	rcu_read_unlock();
	return count;
}

static ssize_t add_mux_store(struct device *dev, struct device_attribute *attr,
			     const char *buf, size_t len)
{
	struct net_device *upper, *parent = to_net_dev(dev);
	struct mux_priv *priv;
	u8 id;
	int err;

	if (kstrtou8(buf, 0, &id) || !id || id == 255)
		return -EINVAL;
	if (!rtnl_trylock())
		return restart_syscall();
	if (mux_devices[id]) {
		err = -EINVAL;
		goto out;
	}
	upper = alloc_netdev(sizeof(*priv), "qmimux%d", NET_NAME_UNKNOWN, mux_setup);
	if (!upper) {
		err = -ENOMEM;
		goto out;
	}
	priv = netdev_priv(upper);
	priv->id = id;
	dev_net_set(upper, dev_net(parent));
	err = register_netdevice(upper);
	if (err) {
		free_netdev(upper);
		goto out;
	}
	err = netdev_upper_dev_link(parent, upper, NULL);
	if (err) {
		unregister_netdevice(upper);
		goto out;
	}
	WRITE_ONCE(mux_devices[id], upper);
	if (atomic_read(&data_opened))
		netif_carrier_on(upper);
	err = len;
out:
	rtnl_unlock();
	return err;
}

static ssize_t del_mux_show(struct device *dev, struct device_attribute *attr, char *buf)
{
	return add_mux_show(dev, attr, buf);
}

static void remove_mux(struct net_device *parent, u8 id)
{
	struct net_device *upper = mux_devices[id];

	WRITE_ONCE(mux_devices[id], NULL);
	netdev_upper_dev_unlink(parent, upper);
	unregister_netdevice(upper);
}

static ssize_t del_mux_store(struct device *dev, struct device_attribute *attr,
			     const char *buf, size_t len)
{
	u8 id;
	int err;

	if (kstrtou8(buf, 0, &id) || !id || id == 255)
		return -EINVAL;
	if (!rtnl_trylock())
		return restart_syscall();
	if (!mux_devices[id])
		err = -EINVAL;
	else {
		remove_mux(to_net_dev(dev), id);
		err = len;
	}
	rtnl_unlock();
	return err;
}

static DEVICE_ATTR_RW(raw_ip);
static DEVICE_ATTR_RW(aggregation);
static DEVICE_ATTR_RW(add_mux);
static DEVICE_ATTR_RW(del_mux);

static struct attribute *qmi_attributes[] = {
	&dev_attr_raw_ip.attr,
	&dev_attr_aggregation.attr,
	&dev_attr_add_mux.attr,
	&dev_attr_del_mux.attr,
	NULL,
};

static const struct attribute_group qmi_group = {
	.name = "qmi",
	.attrs = qmi_attributes,
};

static int data_net_open(struct net_device *dev)
{
	netif_start_queue(dev);
	return 0;
}

static int data_net_stop(struct net_device *dev)
{
	netif_stop_queue(dev);
	return 0;
}

static netdev_tx_t data_net_xmit(struct sk_buff *skb, struct net_device *dev)
{
	if (!atomic_read(&data_opened) ||
	    (dev != data_netdev) != (atomic_read(&data_aggregation) == 5) ||
	    skb_queue_len(&data_packets) >= 256) {
		dev->stats.tx_dropped++;
		dev_kfree_skb_any(skb);
		return NETDEV_TX_OK;
	}
	dev->stats.tx_packets++;
	dev->stats.tx_bytes += skb->len;
	skb_queue_tail(&data_packets, skb);
	wake_up_interruptible(&data_wait);
	return NETDEV_TX_OK;
}

static const struct net_device_ops data_net_ops = {
	.ndo_open = data_net_open,
	.ndo_stop = data_net_stop,
	.ndo_start_xmit = data_net_xmit,
};

static void data_net_setup(struct net_device *dev)
{
	dev->netdev_ops = &data_net_ops;
	dev->type = ARPHRD_NONE;
	dev->flags = IFF_POINTOPOINT | IFF_NOARP;
	dev->mtu = 1400;
	dev->min_mtu = 576;
	dev->max_mtu = 1500;
	dev->addr_len = 0;
	dev->sysfs_groups[0] = &qmi_group;
	netif_carrier_off(dev);
}

static int data_file_open(struct inode *inode, struct file *file)
{
	struct net_device *upper;
	struct list_head *iter;

	mutex_lock(&data_mode_lock);
	if (atomic_cmpxchg(&data_opened, 0, 1)) {
		mutex_unlock(&data_mode_lock);
		return -EBUSY;
	}
	if (netif_running(data_netdev))
		netif_wake_queue(data_netdev);
	netif_carrier_on(data_netdev);
	rcu_read_lock();
	netdev_for_each_upper_dev_rcu(data_netdev, upper, iter)
		netif_carrier_on(upper);
	rcu_read_unlock();
	mutex_unlock(&data_mode_lock);
	return 0;
}

static int data_file_release(struct inode *inode, struct file *file)
{
	struct net_device *upper;
	struct list_head *iter;

	mutex_lock(&data_mode_lock);
	netif_carrier_off(data_netdev);
	rcu_read_lock();
	netdev_for_each_upper_dev_rcu(data_netdev, upper, iter)
		netif_carrier_off(upper);
	rcu_read_unlock();
	netif_tx_disable(data_netdev);
	skb_queue_purge(&data_packets);
	atomic_set(&data_opened, 0);
	mutex_unlock(&data_mode_lock);
	return 0;
}

static ssize_t data_file_read(struct file *file, char __user *buf, size_t count,
			      loff_t *offset)
{
	struct sk_buff *skb;
	size_t len;
	int err;

	for (;;) {
		skb = skb_dequeue(&data_packets);
		if (skb)
			break;
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		err = wait_event_interruptible(data_wait, !skb_queue_empty(&data_packets));
		if (err)
			return err;
	}
	if (count < skb->len) {
		skb_queue_head(&data_packets, skb);
		return -EMSGSIZE;
	}
	len = skb->len;
	err = skb_linearize(skb);
	if (!err && copy_to_user(buf, skb->data, len))
		err = -EFAULT;
	kfree_skb(skb);
	return err ? err : len;
}

static ssize_t data_file_write(struct file *file, const char __user *buf,
			       size_t count, loff_t *offset)
{
	struct sk_buff *skb;
	struct net_device *target = data_netdev;
	size_t packet_len = count;
	u8 version;

	if (count < 20 || count > data_netdev->mtu + 4)
		return -EMSGSIZE;
	skb = netdev_alloc_skb_ip_align(data_netdev, count);
	if (!skb)
		return -ENOMEM;
	if (copy_from_user(skb_put(skb, count), buf, count)) {
		kfree_skb(skb);
		return -EFAULT;
	}
	rcu_read_lock();
	version = skb->data[0] >> 4;
	if ((version != 4 && version != 6) != (atomic_read(&data_aggregation) == 5)) {
		rcu_read_unlock();
		kfree_skb(skb);
		return -EINVAL;
	}
	if (version != 4 && version != 6) {
		u8 id = skb->data[1], padding = skb->data[0] & 0x3f;
		u16 length = get_unaligned_be16(skb->data + 2);

		if (skb->data[0] & 0xc0 || !id || id == 255 ||
		    length != count - 4 || padding > length ||
		    !(target = READ_ONCE(mux_devices[id]))) {
			rcu_read_unlock();
			kfree_skb(skb);
			return -EINVAL;
		}
		skb_pull(skb, 4);
		skb_trim(skb, length - padding);
		packet_len = skb->len;
		if (packet_len < 20) {
			rcu_read_unlock();
			kfree_skb(skb);
			return -EINVAL;
		}
		version = skb->data[0] >> 4;
	}
	if (version != 4 && (version != 6 || count < 40)) {
		rcu_read_unlock();
		kfree_skb(skb);
		return -EINVAL;
	}
	if (packet_len > target->mtu || (version == 6 && packet_len < 40)) {
		rcu_read_unlock();
		kfree_skb(skb);
		return -EINVAL;
	}
	skb->dev = target;
	skb->protocol = htons(version == 4 ? ETH_P_IP : ETH_P_IPV6);
	skb_reset_network_header(skb);
	target->stats.rx_packets++;
	target->stats.rx_bytes += packet_len;
	netif_rx(skb);
	rcu_read_unlock();
	return count;
}

static __poll_t data_file_poll(struct file *file, poll_table *wait)
{
	poll_wait(file, &data_wait, wait);
	return EPOLLOUT | EPOLLWRNORM |
		(!skb_queue_empty(&data_packets) ? EPOLLIN | EPOLLRDNORM : 0);
}

static const struct file_operations data_fops = {
	.owner = THIS_MODULE,
	.open = data_file_open,
	.release = data_file_release,
	.read = data_file_read,
	.write = data_file_write,
	.poll = data_file_poll,
};

static struct miscdevice data_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "zxic-ip-bridge",
	.fops = &data_fops,
	.mode = 0600,
};

static int port_start(struct wwan_port *port)
{
	return 0;
}

static void port_stop(struct wwan_port *port)
{
}

static int port_tx(struct wwan_port *port, struct sk_buff *skb)
{
	struct bridge *b = wwan_port_get_drvdata(port);

	skb_queue_tail(&b->requests, skb);
	wake_up_interruptible(&b->wait);
	return 0;
}

static const struct wwan_port_ops port_ops = {
	.start = port_start,
	.stop = port_stop,
	.tx = port_tx,
};

static int bridge_open(struct inode *inode, struct file *file)
{
	struct wwan_port_caps caps = { .frag_len = 65536 };
	struct wwan_port *port;

	if (atomic_cmpxchg(&bridge.opened, 0, 1))
		return -EBUSY;
	port = wwan_create_port(bridge.parent, WWAN_PORT_QMI, &port_ops,
				&caps, &bridge);
	if (IS_ERR(port)) {
		atomic_set(&bridge.opened, 0);
		return PTR_ERR(port);
	}
	bridge.port = port;
	file->private_data = &bridge;
	return 0;
}

static int bridge_release(struct inode *inode, struct file *file)
{
	wwan_remove_port(bridge.port);
	bridge.port = NULL;
	skb_queue_purge(&bridge.requests);
	atomic_set(&bridge.opened, 0);
	return 0;
}

static ssize_t bridge_read(struct file *file, char __user *buf, size_t count,
			   loff_t *offset)
{
	struct bridge *b = file->private_data;
	struct sk_buff *skb;
	int err;
	size_t len;

	for (;;) {
		skb = skb_dequeue(&b->requests);
		if (skb)
			break;
		if (file->f_flags & O_NONBLOCK)
			return -EAGAIN;
		err = wait_event_interruptible(b->wait, !skb_queue_empty(&b->requests));
		if (err)
			return err;
	}
	if (count < skb->len) {
		skb_queue_head(&b->requests, skb);
		return -EMSGSIZE;
	}
	len = skb->len;
	err = skb_linearize(skb);
	if (!err && copy_to_user(buf, skb->data, len))
		err = -EFAULT;
	kfree_skb(skb);
	return err ? err : len;
}

static ssize_t bridge_write(struct file *file, const char __user *buf,
			    size_t count, loff_t *offset)
{
	struct bridge *b = file->private_data;
	struct sk_buff *skb;

	if (count > 65536)
		return -EMSGSIZE;
	skb = alloc_skb(count, GFP_KERNEL);
	if (!skb)
		return -ENOMEM;
	if (copy_from_user(skb_put(skb, count), buf, count)) {
		kfree_skb(skb);
		return -EFAULT;
	}
	wwan_port_rx(b->port, skb);
	return count;
}

static __poll_t bridge_poll(struct file *file, poll_table *wait)
{
	struct bridge *b = file->private_data;

	poll_wait(file, &b->wait, wait);
	return EPOLLOUT | EPOLLWRNORM |
		(!skb_queue_empty(&b->requests) ? EPOLLIN | EPOLLRDNORM : 0);
}

static const struct file_operations bridge_fops = {
	.owner = THIS_MODULE,
	.open = bridge_open,
	.release = bridge_release,
	.read = bridge_read,
	.write = bridge_write,
	.poll = bridge_poll,
};

static struct miscdevice bridge_misc = {
	.minor = MISC_DYNAMIC_MINOR,
	.name = "zxic-qmi-bridge",
	.fops = &bridge_fops,
	.mode = 0600,
};

static int __init bridge_init(void)
{
	char parent_name[32];
	int err;

	skb_queue_head_init(&bridge.requests);
	init_waitqueue_head(&bridge.wait);
	atomic_set(&bridge.opened, 0);
	snprintf(parent_name, sizeof(parent_name), "zxic-qmi:1.%u", interface_number);
	bridge.parent = root_device_register(parent_name);
	if (IS_ERR(bridge.parent))
		return PTR_ERR(bridge.parent);
	err = misc_register(&bridge_misc);
	if (err)
		goto unregister_parent;
	if (!data_port)
		return 0;
	skb_queue_head_init(&data_packets);
	data_netdev = alloc_netdev(0, "zxic%d", NET_NAME_UNKNOWN, data_net_setup);
	if (!data_netdev) {
		err = -ENOMEM;
		goto unregister_bridge;
	}
	SET_NETDEV_DEV(data_netdev, bridge.parent);
	err = register_netdev(data_netdev);
	if (err)
		goto free_data_netdev;
	err = misc_register(&data_misc);
	if (!err)
		return 0;
	unregister_netdev(data_netdev);
free_data_netdev:
	free_netdev(data_netdev);
unregister_bridge:
	misc_deregister(&bridge_misc);
unregister_parent:
	root_device_unregister(bridge.parent);
	return err;
}

static void __exit bridge_exit(void)
{
	if (data_port) {
		int id;

		misc_deregister(&data_misc);
		rtnl_lock();
		for (id = 1; id < 255; id++)
			if (mux_devices[id])
				remove_mux(data_netdev, id);
		rtnl_unlock();
		unregister_netdev(data_netdev);
		skb_queue_purge(&data_packets);
		free_netdev(data_netdev);
	}
	misc_deregister(&bridge_misc);
	root_device_unregister(bridge.parent);
}

module_init(bridge_init);
module_exit(bridge_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("ZXIC QMI userspace bridge");
