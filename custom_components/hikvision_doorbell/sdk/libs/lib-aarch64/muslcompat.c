/*
 * The bundled OpenSSL 1.1 needs functions that musl (Home Assistant OS) does not have, so it cannot be
 * loaded there. Without it HCNetSDK sends a login without its key and the device answers with error 29.
 *
 * ucontext is only used for OpenSSL's async jobs, which HCNetSDK never starts. Reporting "not supported" is enough.
 *
 * clang --target=aarch64-linux-gnu -O2 -fPIC -fno-stack-protector -ffreestanding -shared -nostdlib -fuse-ld=lld \
 *   -Wl,-soname,libmuslcompat.so -Wl,--hash-style=both -Wl,-z,max-page-size=65536 -o libmuslcompat.so muslcompat.c
 */
extern int pthread_atfork(void (*)(void), void (*)(void), void (*)(void));
extern char *strdup(const char *);

int getcontext(void *context) { (void)context; return -1; }
int setcontext(const void *context) { (void)context; return -1; }
void makecontext(void *context, void (*start)(void), int count, ...) { (void)context; (void)start; (void)count; }

int __register_atfork(void (*prepare)(void), void (*parent)(void), void (*child)(void), void *dso) {
    (void)dso;
    return pthread_atfork(prepare, parent, child);
}

char *__strdup(const char *text) { return strdup(text); }
