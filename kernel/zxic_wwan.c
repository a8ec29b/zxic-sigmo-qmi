// SPDX-License-Identifier: GPL-2.0-only
#include <linux/device.h>
#include <linux/fs.h>
#include <linux/miscdevice.h>
#include <linux/module.h>
#include <linux/poll.h>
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
	int err;

	skb_queue_head_init(&bridge.requests);
	init_waitqueue_head(&bridge.wait);
	atomic_set(&bridge.opened, 0);
	bridge.parent = root_device_register("zxic-qmi");
	if (IS_ERR(bridge.parent))
		return PTR_ERR(bridge.parent);
	err = misc_register(&bridge_misc);
	if (err)
		root_device_unregister(bridge.parent);
	return err;
}

static void __exit bridge_exit(void)
{
	misc_deregister(&bridge_misc);
	root_device_unregister(bridge.parent);
}

module_init(bridge_init);
module_exit(bridge_exit);
MODULE_LICENSE("GPL");
MODULE_DESCRIPTION("ZXIC QMI userspace bridge");
