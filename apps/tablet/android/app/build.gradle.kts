import java.util.Properties
import java.io.FileInputStream

plugins {
    id("com.android.application")
    id("kotlin-android")
    // The Flutter Gradle Plugin must be applied after the Android and Kotlin Gradle plugins.
    id("dev.flutter.flutter-gradle-plugin")
}

// Release signing — load from android/key.properties (gitignored).
// If the file is missing (e.g. a contributor without the keystore),
// fall back to debug signing so the project still builds locally.
val keystoreProperties = Properties()
val keystorePropertiesFile = rootProject.file("key.properties")
val hasReleaseSigning = keystorePropertiesFile.exists()
if (hasReleaseSigning) {
    keystoreProperties.load(FileInputStream(keystorePropertiesFile))
}

android {
    namespace = "kz.smartvend.m102_tester"
    compileSdk = flutter.compileSdkVersion
    ndkVersion = flutter.ndkVersion

    compileOptions {
        sourceCompatibility = JavaVersion.VERSION_17
        targetCompatibility = JavaVersion.VERSION_17
    }

    kotlinOptions {
        jvmTarget = JavaVersion.VERSION_17.toString()
    }

    // Skip Android Lint on release builds. We already run `flutter
    // analyze` from release.ps1 before the Gradle build, which covers
    // the Dart side. The native `lintVitalAnalyzeRelease` task tends
    // to lock its on-disk cache files on Windows (jars under
    // build/app/intermediates/lint-cache/) and crashes the whole
    // assembleRelease with a FileSystemException when something else
    // touches that directory — IDE indexing, antivirus, leftover
    // Gradle daemon — which is unrelated to actual lint findings.
    lint {
        checkReleaseBuilds = false
        abortOnError = false
    }

    defaultConfig {
        // Для staging-сборки: TABLET_APP_ID=kz.microvend.staging flutter run ...
        // Тогда тестовое приложение ставится рядом с боевым и не обновляет его.
        // namespace (пакет кода) остаётся прежним, меняется только id установки.
        // Без переменной — боевой id, релизы не меняются.
        applicationId = System.getenv("TABLET_APP_ID")?.takeIf { it.isNotBlank() }
            ?: "kz.smartvend.m102_tester"
        minSdk = flutter.minSdkVersion
        targetSdk = flutter.targetSdkVersion
        versionCode = flutter.versionCode
        versionName = flutter.versionName
    }

    signingConfigs {
        if (hasReleaseSigning) {
            create("release") {
                keyAlias = keystoreProperties["keyAlias"] as String
                keyPassword = keystoreProperties["keyPassword"] as String
                storeFile = file(keystoreProperties["storeFile"] as String)
                storePassword = keystoreProperties["storePassword"] as String

                // Sign with every scheme, v1 included.
                //
                // Gradle drops v1 (JAR) signing on its own once minSdk
                // reaches 24, and for ordinary installs that is right —
                // v2 is verified faster and covers the whole archive.
                //
                // QR provisioning is not an ordinary install. Android's
                // ManagedProvisioning verifies the DPC it just downloaded
                // through getPackageArchiveInfo(GET_SIGNATURES), the
                // deprecated path, and on AOSP-derived builds that path
                // does not reliably see a v2-only signature — provisioning
                // then dies with a bare "something went wrong" right after
                // the code is scanned.
                //
                // The signing certificate is the same either way, so the
                // checksum baked into the QR payload stays valid.
                enableV1Signing = true
                enableV2Signing = true
                enableV3Signing = true
            }
        }
    }

    buildTypes {
        release {
            // Use the release keystore when key.properties is present.
            // Falls back to debug signing for contributors who don't
            // have the production keystore — their builds run locally
            // but can't push updates to production tablets.
            signingConfig = if (hasReleaseSigning) {
                signingConfigs.getByName("release")
            } else {
                signingConfigs.getByName("debug")
            }
        }
        debug {
            // Sign debug builds with the release keystore too. Without
            // this, `flutter run --debug` can't update an existing
            // release install — Android refuses with
            // INSTALL_FAILED_UPDATE_INCOMPATIBLE. Since the tablet is
            // device-owner with the release-signed APK, normal uninstall
            // is also blocked, so we'd lose hot-reload entirely.
            // Falls back to the default debug.keystore for contributors
            // without the production keystore.
            if (hasReleaseSigning) {
                signingConfig = signingConfigs.getByName("release")
            }
        }
    }
}

flutter {
    source = "../.."
}
