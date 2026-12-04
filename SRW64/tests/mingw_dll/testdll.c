/* DLL compiled by MinGW for the DLL roundtrip test: DllMain, exported functions and data, a switch table,
   floating point, a callback and a function pointer table in data (relocations) */
#include <windows.h>
#include <math.h>

__declspec(dllexport) int dll_attach_count = 0;
__declspec(dllexport) int dll_detach_seen = 0;

static int square(int x) { return x * x; }
static int cube(int x) { return x * x * x; }
static int (*const ops[])(int) = { square, cube };
static const char *const names[] = { "zero", "one", "two", "three", "four", "five", "six" };

__declspec(dllexport) int dll_add(int a, int b) { return a + b; }

__declspec(dllexport) const char *dll_name(int i) { return (i >= 0 && i < 7) ? names[i] : "none"; }

__declspec(dllexport) __attribute__((noinline)) int dll_switch(int v)
{
    switch (v)
    {
        case 0: return 3;
        case 1: return 5;
        case 2: return 8;
        case 3: return 13;
        case 4: return 21;
        case 5: return 34;
        case 6: return 55;
        default: return -1;
    }
}

__declspec(dllexport) double dll_math(double x) { return sqrt(x) * 2.0 + sin(x); }

__declspec(dllexport) int dll_apply(int which, int x) { return ops[which & 1](x); }

__declspec(dllexport) int dll_callback(int (*cb)(int), int n)
{
    int i, sum = 0;
    for (i = 0; i < n; i++) sum += cb(i);
    return sum;
}

BOOL WINAPI DllMain(HINSTANCE instance, DWORD reason, LPVOID reserved)
{
    (void)instance; (void)reserved;
    if (reason == DLL_PROCESS_ATTACH) dll_attach_count++;
    if (reason == DLL_PROCESS_DETACH) dll_detach_seen = 1;
    return TRUE;
}
