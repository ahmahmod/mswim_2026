/*
 * Copyright (C) 2017 Freie Universität Berlin
 *
 * This file is subject to the terms and conditions of the GNU Lesser
 * General Public License v2.1. See the file LICENSE in the top level
 * directory for more details.
 */

/**
 * @{
 *
 * @file
 * @author  Martine Lenders <m.lenders@fu-berlin.de>
 */

#include <assert.h>
#include <errno.h>
#include <stdio.h>

#include "_nib-internal.h"

#include "net/gnrc/ipv6/nib.h"
#include "net/gnrc/ipv6/nib/ft.h"
#include "ztimer.h"

#define ENABLE_DEBUG_CONVERGENCE (0)
/* Enable debug on gnrc_rpl as well */
// #define NUM_FT_ENTRIES (16) /**< Number of entries in the forwarding table */

// static bool printed = false;
int gnrc_ipv6_nib_ft_get(const ipv6_addr_t *dst, gnrc_pktsnip_t *pkt,
                         gnrc_ipv6_nib_ft_t *fte)
{
    int res;

    assert((dst != NULL) && (fte != NULL));
    _nib_acquire();
    res = _nib_get_route(dst, pkt, fte);
    _nib_release();
    return res;
}

static void _check_ft_entries_count(void)
{
    gnrc_ipv6_nib_ft_t fte;
    void *state = NULL;
    int count = 0;

    while (gnrc_ipv6_nib_ft_iter(NULL, 0, &state, &fte)) {
        count++;
    }
    // if ((count == (NUM_FT_ENTRIES + 2) ) || (count == 3)) {
        // if (!printed) {
            uint32_t now = ztimer_now(ZTIMER_MSEC);
            printf("Time when FT reached  %d entries: %" PRIu32 " ms\n", count-2, now);
        // }
        // if (count == (NUM_FT_ENTRIES+2)) {
        //     printed = true;
        // }
    // }
}

int gnrc_ipv6_nib_ft_add(const ipv6_addr_t *dst, unsigned dst_len,
                         const ipv6_addr_t *next_hop, unsigned iface,
                         uint16_t ltime)
{
    int res = 0;
    bool is_default_route = ((dst == NULL) || (dst_len == 0) ||
                             ipv6_addr_is_unspecified(dst));

    if ((iface == 0) || (iface > 7) || ((is_default_route) && (next_hop == NULL))) {
        return -EINVAL;
    }
    _nib_acquire();
    if (is_default_route) {
        _nib_dr_entry_t *ptr;

        ptr = _nib_drl_add(next_hop, iface);
        if (ptr == NULL) {
            res = -ENOMEM;
        }
        else {
            _prime_def_router = ptr;
            if (ltime > 0) {
                _evtimer_add(ptr, GNRC_IPV6_NIB_RTR_TIMEOUT,
                             &ptr->rtr_timeout, ltime * MS_PER_SEC);
            }
        }
    }
#if IS_ACTIVE(CONFIG_GNRC_IPV6_NIB_ROUTER)
    else {
        _nib_offl_entry_t *ptr;

        dst_len = (dst_len > 128) ? 128 : dst_len;
        ptr = _nib_ft_add(next_hop, iface, dst, dst_len);
        if (ptr == NULL) {
            res = -ENOMEM;
        }
        else if (ltime > 0) {
            _evtimer_add(ptr, GNRC_IPV6_NIB_ROUTE_TIMEOUT,
                         &ptr->route_timeout, ltime * MS_PER_SEC);
        }
    }
#else /* CONFIG_GNRC_IPV6_NIB_ROUTER */
    else {
        res = -ENOTSUP;
    }
#endif
    _nib_release();

    if (ENABLE_DEBUG_CONVERGENCE){
        _check_ft_entries_count();
    }
    return res;
}

void gnrc_ipv6_nib_ft_del(const ipv6_addr_t *dst, unsigned dst_len)
{
    _nib_acquire();
    if ((dst == NULL) || (dst_len == 0) || ipv6_addr_is_unspecified(dst)) {
        _nib_dr_entry_t *entry = _nib_drl_get_dr();

        if (entry != NULL) {
            _nib_drl_remove(entry);
        }
    }
#if IS_ACTIVE(CONFIG_GNRC_IPV6_NIB_ROUTER)
    else {
        _nib_offl_entry_t *entry = NULL;

        while ((entry = _nib_offl_iter(entry))) {
            if ((entry->pfx_len == dst_len) &&
                (ipv6_addr_match_prefix(&entry->pfx, dst) >= dst_len)) {
                _nib_ft_remove(entry);
                break;
            }
        }
    }
#endif
    _nib_release();
}

bool gnrc_ipv6_nib_ft_iter(const ipv6_addr_t *next_hop, unsigned iface,
                          void **state, gnrc_ipv6_nib_ft_t *fte)
{
    _nib_dr_entry_t *entry;
    assert((state != NULL) && (fte != NULL));

    if ((*state == NULL) || _nib_offl_is_entry(*state)) {
        _nib_offl_entry_t *offl = *state;

        while ((offl = _nib_offl_iter(offl))) {
            assert(offl->mode != 0);
            if ((offl->next_hop != NULL) &&
                ((iface == 0) || (iface == _nib_onl_get_if(offl->next_hop))) &&
                ((next_hop == NULL) || ipv6_addr_equal(&offl->next_hop->ipv6,
                                                       next_hop))) {
                _nib_ft_get(offl, fte);
                *state = offl;
                return true;
            }
        }
        *state = NULL;
    }
    entry = *state;
    while ((entry = _nib_drl_iter(entry))) {
        if ((entry->next_hop != NULL) &&
            ((iface == 0) || (iface == _nib_onl_get_if(entry->next_hop))) &&
            ((next_hop == NULL) || ipv6_addr_equal(&entry->next_hop->ipv6,
                                                   next_hop))) {
            _nib_drl_ft_get(entry, fte);
            break;
        }
    }
    *state = entry;
    return (*state != NULL);
}

void gnrc_ipv6_nib_ft_print(const gnrc_ipv6_nib_ft_t *fte)
{
    char addr_str[IPV6_ADDR_MAX_STR_LEN];

    if ((fte->dst_len == 0) || ipv6_addr_is_unspecified(&fte->dst)) {
        printf("default%s ", (fte->primary ? "*" : ""));
    }
    else {
        printf("%s/%u ", ipv6_addr_to_str(addr_str, &fte->dst, sizeof(addr_str)),
               fte->dst_len);
    }
    if (!ipv6_addr_is_unspecified(&fte->next_hop)) {
        printf("via %s ", ipv6_addr_to_str(addr_str, &fte->next_hop,
                                           sizeof(addr_str)));
    }
    printf("dev #%u\n", fte->iface);
}

/** @} */
