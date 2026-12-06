#define _GNU_SOURCE
#include <errno.h>
#include <linux/audit.h>
#include <linux/filter.h>
#include <linux/seccomp.h>
#include <stddef.h>
#include <stdint.h>
#include <sys/prctl.h>
#include <sys/resource.h>
#include <sys/syscall.h>
#include <unistd.h>

#define DENY_SYSCALL(nr) \
    BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, (nr), 0, 1), \
    BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA))

static int install_strict_postinit_seccomp(void) {
    struct rlimit rl_zero = {0, 0};
    if (setrlimit(RLIMIT_FSIZE, &rl_zero) != 0) {
        return -1;
    }
    if (setrlimit(RLIMIT_CORE, &rl_zero) != 0) {
        return -2;
    }

    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        return -3;
    }

    struct sock_filter filter[] = {
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, arch)),
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, AUDIT_ARCH_X86_64, 1, 0),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_KILL_PROCESS),

        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, nr)),

        /* Allow newfstatat ONLY on stdio fds 0, 1, 2 for clean process exit */
        BPF_JUMP(BPF_JMP | BPF_JEQ | BPF_K, __NR_newfstatat, 0, 4),
        BPF_STMT(BPF_LD | BPF_W | BPF_ABS, offsetof(struct seccomp_data, args[0])),
        BPF_JUMP(BPF_JMP | BPF_JGT | BPF_K, 2, 0, 1),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ERRNO | (EPERM & SECCOMP_RET_DATA)),
        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),

        /* Deny all filesystem open/read/write/stat/dir/mutate syscalls */
        DENY_SYSCALL(__NR_open),
        DENY_SYSCALL(__NR_openat),
        DENY_SYSCALL(437),
        DENY_SYSCALL(__NR_creat),
        DENY_SYSCALL(__NR_stat),
        DENY_SYSCALL(__NR_lstat),
        DENY_SYSCALL(332),
        DENY_SYSCALL(__NR_access),
        DENY_SYSCALL(__NR_faccessat),
        DENY_SYSCALL(439),
        DENY_SYSCALL(__NR_getdents),
        DENY_SYSCALL(__NR_getdents64),
        DENY_SYSCALL(__NR_readlink),
        DENY_SYSCALL(__NR_readlinkat),
        DENY_SYSCALL(__NR_unlink),
        DENY_SYSCALL(__NR_unlinkat),
        DENY_SYSCALL(__NR_mkdir),
        DENY_SYSCALL(__NR_mkdirat),
        DENY_SYSCALL(__NR_rmdir),
        DENY_SYSCALL(__NR_rename),
        DENY_SYSCALL(__NR_renameat),
        DENY_SYSCALL(__NR_renameat2),
        DENY_SYSCALL(__NR_chmod),
        DENY_SYSCALL(__NR_fchmod),
        DENY_SYSCALL(__NR_fchmodat),
        DENY_SYSCALL(__NR_chown),
        DENY_SYSCALL(__NR_fchown),
        DENY_SYSCALL(__NR_fchownat),
        DENY_SYSCALL(__NR_lchown),
        DENY_SYSCALL(__NR_truncate),
        DENY_SYSCALL(__NR_ftruncate),
        DENY_SYSCALL(__NR_link),
        DENY_SYSCALL(__NR_linkat),
        DENY_SYSCALL(__NR_symlink),
        DENY_SYSCALL(__NR_symlinkat),

        /* Deny all process creation & signaling syscalls */
        DENY_SYSCALL(__NR_execve),
        DENY_SYSCALL(__NR_execveat),
        DENY_SYSCALL(__NR_fork),
        DENY_SYSCALL(__NR_vfork),
        DENY_SYSCALL(__NR_clone),
        DENY_SYSCALL(435),
        DENY_SYSCALL(__NR_kill),
        DENY_SYSCALL(__NR_tkill),
        DENY_SYSCALL(__NR_tgkill),
        DENY_SYSCALL(__NR_ptrace),

        /* Deny all network syscalls */
        DENY_SYSCALL(__NR_socket),
        DENY_SYSCALL(__NR_connect),
        DENY_SYSCALL(__NR_bind),
        DENY_SYSCALL(__NR_listen),
        DENY_SYSCALL(__NR_accept),
        DENY_SYSCALL(__NR_accept4),
        DENY_SYSCALL(__NR_sendto),
        DENY_SYSCALL(__NR_recvfrom),
        DENY_SYSCALL(__NR_sendmsg),
        DENY_SYSCALL(__NR_recvmsg),
        DENY_SYSCALL(__NR_socketpair),

        BPF_STMT(BPF_RET | BPF_K, SECCOMP_RET_ALLOW),
    };

    struct sock_fprog prog = {
        .len = (unsigned short)(sizeof(filter) / sizeof(filter[0])),
        .filter = filter,
    };

    if (prctl(PR_SET_SECCOMP, SECCOMP_MODE_FILTER, &prog, 0, 0) != 0) {
        return -4;
    }

    /* Mandatory kernel syscall self-verification inside C addon before returning success:
       1. socket(AF_INET, SOCK_STREAM, 0) MUST return -1 with errno == EPERM
       2. openat(AT_FDCWD, "/", O_RDONLY) MUST return -1 with errno == EPERM
       3. getdents64(0, NULL, 0) MUST return -1 with errno == EPERM
    */
    errno = 0;
    if (syscall(__NR_socket, 2, 1, 0) != -1 || errno != EPERM) {
        return -5;
    }
    errno = 0;
    if (syscall(__NR_openat, -100, "/", 0) != -1 || errno != EPERM) {
        return -6;
    }
    errno = 0;
    if (syscall(__NR_getdents64, 0, NULL, 0) != -1 || errno != EPERM) {
        return -7;
    }
    return 0;
}

void* napi_register_module_v1(void* env, void* exports) {
    (void)env;
    if (install_strict_postinit_seccomp() != 0) {
        return NULL;
    }
    return exports;
}
