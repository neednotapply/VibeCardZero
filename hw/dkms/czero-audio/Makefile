# Out-of-tree build of two *mainline* ASoC drivers that the Raspberry Pi kernel
# package does not enable: the Everest ES8389 codec and the GPIO speaker amplifier.
# Sources are unmodified copies from raspberrypi/linux rpi-6.18.y (GPL-2.0-only).
# DKMS rebuilds them automatically whenever a new kernel is installed.

snd-soc-es8389-y := es8389.o
snd-soc-simple-amplifier-y := simple-amplifier.o
obj-m += snd-soc-es8389.o snd-soc-simple-amplifier.o

KVER ?= $(shell uname -r)
KDIR ?= /lib/modules/$(KVER)/build

all:
	$(MAKE) -C $(KDIR) M=$(CURDIR) modules

clean:
	$(MAKE) -C $(KDIR) M=$(CURDIR) clean
