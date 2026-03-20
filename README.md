# flutter-android-sdk-builder

Compila o Flutter SDK para Linux ARM64 no GitHub Actions e gera os três arquivos necessários para embutir o SDK em um APK Android:

| Arquivo | Destino no APK | Descrição |
|---|---|---|
| `libflutter_tool.so` | `jniLibs/arm64-v8a/` | Binário executável do Flutter CLI |
| `libdart.so` | `jniLibs/arm64-v8a/` | Dart VM |
| `flutter_sdk.tar.zst` | `assets/` | Restante do SDK (packages, snapshots, etc.) |

Os binários são renomeados para `.so` porque o Android só concede permissão de execução para arquivos instalados em `nativeLibraryDir`. O RPATH é patchado com `patchelf` para `$ORIGIN` para que dependências `.so` sejam encontradas na mesma pasta.

---

## Como usar

### 1. Disparar o build

Vá em **Actions → Build Flutter SDK for Android APK → Run workflow**.

Parâmetros opcionais:
- `flutter_version` — versão específica (ex: `3.29.2`) ou canal (`stable`, `beta`). Deixe em branco para usar o `config.toml`.
- `lto` — Link-Time Optimization (binário menor, build muito mais lento).

### 2. Baixar os artefatos

Após o build, os arquivos ficam disponíveis em:
- **GitHub Release**: tag `android-sdk-{version}-arm64`
- **Actions Artifact**: `flutter-android-sdk-{version}-arm64`

### 3. Integrar no APK (flutter-android-sdk-apk)

```bash
# Baixar e extrair o release
unzip flutter-android-sdk-*.zip -d sdk_files/

# Copiar .so para jniLibs
cp sdk_files/libflutter_tool.so  app/src/main/jniLibs/arm64-v8a/
cp sdk_files/libdart.so          app/src/main/jniLibs/arm64-v8a/

# Copiar SDK archive para assets
cp sdk_files/flutter_sdk.tar.zst app/src/main/assets/
cp sdk_files/sdk_version.txt     app/src/main/assets/

# Atualizar SDK_VERSION em MainActivity.kt para o valor de sdk_version.txt
# Depois compilar o APK:
./gradlew assembleRelease
```

---

## Pipeline de build

```
maximize-build-space     → 80+ GB em /mnt/build
  ↓
disk cleanup             → rm dotnet, android, jvm, docker...
  ↓
redirect flutter/ → /mnt/build/flutter   (ANTES do clone)
  ↓
depot_tools setup        → git clone em /mnt/build/depot_tools
  ↓
flutter clone            → flutter/flutter @ {version}
  ↓
gclient sync             → engine/src + Dart source (~20 GB)
  ↓
install sysroot          → ARM64 cross-compilation sysroot
  ↓
GN configure             → gera build files ninja
  ↓
ninja build (release)    → compila engine + Dart SDK ARM64
  ↓
assemble                 → copia artefatos para flutter/bin/cache/
  ↓
flutter --version        → dispara compilação AOT do flutter_tool
  ↓
package_for_android      → libflutter_tool.so + libdart.so + flutter_sdk.tar.zst
  ↓
GitHub Release           → publica os artefatos
```

---

## Estrutura do projeto

```
flutter-android-sdk-builder/
├── .github/workflows/
│   └── build.yml        ← GitHub Actions pipeline
├── build.py             ← pipeline steps (clone/sync/build/package)
├── config.toml          ← versão, arch, sysroot packages
├── .gclient             ← gclient config (quais deps baixar)
├── requirements.txt     ← dependências Python
└── README.md
```

---

## Por que não usar o Flutter SDK pré-compilado para Linux x64?

O SDK oficial do Flutter para Linux é compilado para x86_64. Dentro de um APK Android rodando em ARM64, você precisa de binários ARM64 — a CPU do celular não consegue executar código x64 nativamente (sem emulação).

Este projeto faz uma compilação cruzada completa: host x86_64 (GitHub runner) → target aarch64-linux-gnu.
