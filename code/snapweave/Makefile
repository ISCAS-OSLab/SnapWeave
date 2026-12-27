obj-m += snapweave.o

KDIR ?= /lib/modules/$(shell uname -r)/build
PWD := $(CURDIR)

.PHONY: all clean test-window

all: snapweave_test
	$(MAKE) -C $(KDIR) M=$(PWD) MO=$(PWD) modules
	chmod +x test_teardown_regression.sh

test-window: test_ra_window
	./test_ra_window

test_ra_window: test_ra_window.c lineage_ra_window.h
	$(CC) -O2 -Wall -Wextra -Werror -o $@ test_ra_window.c

snapweave_test: snapweave_test.c snapweave_uapi.h lineage_lookup.h
	$(CC) -O2 -Wall -Wextra -Werror -o $@ snapweave_test.c

clean:
	$(MAKE) -C $(KDIR) M=$(PWD) MO=$(PWD) clean
	rm -f snapweave_test
