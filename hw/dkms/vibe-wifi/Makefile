# Out-of-tree build of the WPA3 fix for the stock brcmfmac driver (see vibe-wifi-fix.c).
# DKMS rebuilds it automatically whenever a new kernel is installed.

obj-m += vibe-wifi-fix.o

KVER ?= $(shell uname -r)
KDIR ?= /lib/modules/$(KVER)/build

all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules

clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) clean
