#pragma once

#include "net/gnrc/netif.h"
#include "net/netdev.h"

#ifdef __cplusplus
extern "C" {
#endif

int gnrc_netif_contikimac_create(gnrc_netif_t *netif, char *stack, int stacksize,
                                 char priority, const char *name, netdev_t *dev);

#ifdef __cplusplus
}
#endif
