// SPDX-License-Identifier: GPL-2.0-only
/*
 * Joining WPA3 networks with the CM0's CYW43439 radio took up to four tries of 18 s each.
 *
 * For WPA3 the driver (brcmfmac) hands each authentication frame to the radio with a packet id and
 * waits for a "sent" event carrying that id. The radio's firmware (7.95.75) often reports the
 * first frame with garbage in place of the id. The driver takes the event for another frame's and
 * waits for 4100 jiffies, over 16 s, with wpa_supplicant stuck in the call. By then the access point
 * has given up.
 *
 * This puts the right id back before the driver looks at it. The driver itself stays the kernel's
 * own: two kprobes read the id on its way out and correct it on its way in. If a new kernel names or
 * numbers things differently, or new firmware gets the id right, this does nothing.
 *
 * In /sys/module/vibe_wifi_fix/parameters, "attached" says whether it found the driver's functions
 * and "fixed" counts the corrections.
 */
#define pr_fmt(fmt) KBUILD_MODNAME ": " fmt

#include <linux/bits.h>
#include <linux/if_ether.h>
#include <linux/kprobes.h>
#include <linux/module.h>
#include <linux/mutex.h>
#include <linux/notifier.h>
#include <linux/string.h>
#include <linux/uaccess.h>
#include <linux/unaligned.h>

#define DRIVER		"brcmfmac_cyw"	/* brcmfmac's part for Infineon (Cypress) radios */
#define EVENT_TXSTATUS	(BIT(31) | 2)	/* BRCMF_E_MGMT_FRAME_TXSTATUS, brcmfmac/fweh.h */

/* struct brcmf_mf_params_le, brcmfmac/cyw/fwil_types.h: the "mgmt_frame" request */
struct mgmt_frame {
	__le32 version;
	__le32 dwell_time;
	__le16 len;
	__le16 frame_control;
	__le16 channel;
	u8 da[ETH_ALEN];
	u8 bssid[ETH_ALEN];
	__le32 packet_id;
	u8 data[];
};

/* the start of struct brcmf_event_msg, brcmfmac/fweh.h */
struct event_msg {
	u16 version;
	u16 flags;
	u32 event_code;
	u32 status;
	u32 reason;
	s32 auth_type;
	u32 datalen;
};

static unsigned int fixed;
module_param(fixed, uint, 0444);
MODULE_PARM_DESC(fixed, "\"sent\" events whose packet id was corrected");

static bool attached;
module_param(attached, bool, 0444);
MODULE_PARM_DESC(attached, "the driver's functions were found");

static u32 last_id;		/* of the newest frame; the driver counts up from 1 */

/*
 * The handlers read through copy_from_kernel_nofault(): should a later driver pass other arguments,
 * that is a failed read here instead of a crash.
 */

/* brcmf_fil_bsscfg_data_set(ifp, name, data, len) */
static int request_pre(struct kprobe *p, struct pt_regs *regs)
{
	static const char wanted[] = "mgmt_frame";
	const void *name = (const void *)regs_get_kernel_argument(regs, 1);
	const void *data = (const void *)regs_get_kernel_argument(regs, 2);
	u32 len = regs_get_kernel_argument(regs, 3);
	char buf[sizeof(wanted)];
	struct mgmt_frame mf;

	if (len < sizeof(mf) || copy_from_kernel_nofault(buf, name, sizeof(buf)) ||
	    memcmp(buf, wanted, sizeof(wanted)) ||
	    copy_from_kernel_nofault(&mf, data, sizeof(mf)))
		return 0;
	WRITE_ONCE(last_id, le32_to_cpu(mf.packet_id));
	return 0;
}

/* brcmf_notify_mgmt_tx_status(ifp, event, data); data is the driver's own copy of the event */
static int txstatus_pre(struct kprobe *p, struct pt_regs *regs)
{
	const void *event = (const void *)regs_get_kernel_argument(regs, 1);
	void *data = (void *)regs_get_kernel_argument(regs, 2);
	u32 last = READ_ONCE(last_id);
	struct event_msg e;
	u32 id;

	if (!last || copy_from_kernel_nofault(&e, event, sizeof(e)) ||
	    e.event_code != EVENT_TXSTATUS || e.datalen < sizeof(id) ||
	    copy_from_kernel_nofault(&id, data, sizeof(id)))
		return 0;
	/* an id from 1 to the newest may be real, if late: leave it to the driver */
	if (!id || id > last) {
		put_unaligned(last, (u32 *)data);
		fixed++;
		pr_info_once("corrected the packet id of a \"sent\" event\n");
	}
	return 0;
}

static struct kprobe request_probe = {
	.symbol_name = "brcmf_fil_bsscfg_data_set",
	.pre_handler = request_pre,
};
static struct kprobe txstatus_probe = {
	.symbol_name = "brcmf_notify_mgmt_tx_status",
	.pre_handler = txstatus_pre,
};
static struct kprobe *probes[] = { &request_probe, &txstatus_probe };

static DEFINE_MUTEX(lock);

static int attach(void)
{
	int i, err = 0;

	mutex_lock(&lock);
	if (!attached) {
		for (i = 0; i < ARRAY_SIZE(probes); i++) {	/* clean for a second use */
			probes[i]->addr = NULL;
			probes[i]->flags = 0;
		}
		last_id = 0;
		err = register_kprobes(probes, ARRAY_SIZE(probes));
		attached = !err;
	}
	mutex_unlock(&lock);
	return err;
}

static void detach(void)
{
	mutex_lock(&lock);
	if (attached)
		unregister_kprobes(probes, ARRAY_SIZE(probes));
	attached = false;
	mutex_unlock(&lock);
}

/* The Wi-Fi driver may load after this module, or be reloaded */
static int driver_event(struct notifier_block *nb, unsigned long state, void *data)
{
	struct module *mod = data;
	int err;

	if (strcmp(mod->name, DRIVER))
		return NOTIFY_DONE;
	if (state == MODULE_STATE_LIVE) {
		err = attach();
		if (err)
			pr_warn("this kernel's " DRIVER " is different (%d): not used\n", err);
	} else if (state == MODULE_STATE_GOING) {
		detach();
	}
	return NOTIFY_DONE;
}

static struct notifier_block driver_nb = { .notifier_call = driver_event };

static int __init vibe_wifi_fix_init(void)
{
	int err = register_module_notifier(&driver_nb);

	if (err)
		return err;
	attach();	/* fails if the driver isn't loaded yet: driver_event attaches then */
	return 0;
}

static void __exit vibe_wifi_fix_exit(void)
{
	unregister_module_notifier(&driver_nb);
	detach();
}

module_init(vibe_wifi_fix_init);
module_exit(vibe_wifi_fix_exit);

MODULE_DESCRIPTION("Corrects the CYW43439 firmware's packet ids so WPA3 joins don't time out");
MODULE_LICENSE("GPL");
