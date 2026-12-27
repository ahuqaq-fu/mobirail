plugins {
    id("com.android.application") version "8.10.1"
    id("org.jetbrains.kotlin.android") version "2.2.21"
}
android {
    namespace = "net.mobirail.mobile"
    compileSdk = 35
    defaultConfig {
        applicationId = "net.mobirail.mobile.preview"
        minSdk = 26
        targetSdk = 35
        versionCode = 15
        versionName = "1.0.0"
    }
    sourceSets["main"].manifest.srcFile("AndroidManifest.xml")
    sourceSets["main"].res.srcDir("res")
    sourceSets["main"].java.srcDir("src")
}
dependencies {
    implementation("computer.iroh:iroh-android:1.2.0")
    implementation("com.google.zxing:core:3.5.3")
    implementation("org.jetbrains.kotlinx:kotlinx-coroutines-android:1.9.0")
}
