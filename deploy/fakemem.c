/*
 * 让 Chrome 进程把物理内存大小读成账号设备配置值。
 *
 * Chrome 的 navigator.deviceMemory 来自系统物理内存；容器通常能看到整台宿主机
 * （128 GB → 上限 32 GB），多个账号会共享同一个服务器级内存指纹。这里只拦截
 * sysinfo / sysconf(_SC_PHYS_PAGES)，并且只在目标值小于真实值时调低，不影响
 * 内存分配行为。仅通过 LD_PRELOAD 注入到 Chrome 进程及其子进程。
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdlib.h>
#include <string.h>
#include <sys/sysinfo.h>
#include <unistd.h>

static unsigned long long target_bytes(void) {
    const char *value = getenv("ACCOUNT_MANAGER_FAKE_RAM_GB");
    unsigned long long gb = value ? strtoull(value, NULL, 10) : 0ULL;
    if (gb < 1ULL || gb > 128ULL) {
        return 0ULL;
    }
    return gb * 1024ULL * 1024ULL * 1024ULL;
}

int sysinfo(struct sysinfo *info) {
    static int (*real)(struct sysinfo *) = NULL;
    if (!real) {
        real = dlsym(RTLD_NEXT, "sysinfo");
    }
    int result = real(info);
    if (result == 0 && info && target_bytes() > 0) {
        unsigned long long unit = info->mem_unit ? (unsigned long long)info->mem_unit : 1ULL;
        unsigned long long target = target_bytes() / unit;
        if ((unsigned long long)info->totalram > target) {
            info->totalram = (unsigned long)target;
            if ((unsigned long long)info->freeram > target) {
                info->freeram = (unsigned long)(target / 2ULL);
            }
        }
    }
    return result;
}

long sysconf(int name) {
    static long (*real)(int) = NULL;
    if (!real) {
        real = dlsym(RTLD_NEXT, "sysconf");
    }
    if (name == _SC_PHYS_PAGES && target_bytes() > 0) {
        long pagesize = real(_SC_PAGESIZE);
        if (pagesize > 0) {
            unsigned long long target = target_bytes() / (unsigned long long)pagesize;
            long actual = real(_SC_PHYS_PAGES);
            if (actual < 0 || target < (unsigned long long)actual) {
                return (long)target;
            }
            return actual;
        }
    }
    return real(name);
}
