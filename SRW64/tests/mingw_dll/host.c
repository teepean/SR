/* host for the DLL roundtrip test: loads the DLL given on the command line and calls its exports */
#include <windows.h>
#include <stdio.h>

static int twice(int x) { return 2 * x + 1; }

int main(int argc, char **argv)
{
    HMODULE m;
    int i, *attach;
    int (*add)(int, int);
    const char *(*name)(int);
    int (*sw)(int);
    double (*math)(double);
    int (*apply)(int, int);
    int (*callback)(int (*)(int), int);

    if (argc < 2) return 1;
    m = LoadLibraryA(argv[1]);
    if (m == NULL) { printf("LoadLibrary failed\n"); return 1; }
    attach = (int *)GetProcAddress(m, "dll_attach_count");
    add = (int (*)(int, int))GetProcAddress(m, "dll_add");
    name = (const char *(*)(int))GetProcAddress(m, "dll_name");
    sw = (int (*)(int))GetProcAddress(m, "dll_switch");
    math = (double (*)(double))GetProcAddress(m, "dll_math");
    apply = (int (*)(int, int))GetProcAddress(m, "dll_apply");
    callback = (int (*)(int (*)(int), int))GetProcAddress(m, "dll_callback");
    if (!attach || !add || !name || !sw || !math || !apply || !callback) { printf("export missing\n"); return 1; }
    printf("attach count = %d\n", *attach);
    printf("dll_add(40, 2) = %d\n", add(40, 2));
    for (i = -1; i <= 7; i++) printf("dll_name(%d) = %s, dll_switch(%d) = %d\n", i, name(i), i, sw(i));
    for (i = 0; i < 4; i++) printf("dll_math(%d) = %.6f\n", i, math(i));
    printf("dll_apply = %d %d\n", apply(0, 7), apply(1, 7));
    printf("dll_callback = %d\n", callback(twice, 10));
    printf("unload = %d\n", FreeLibrary(m) ? 1 : 0);
    return 0;
}
