set -x
RT=$(python3 -c "import json;print([r['identifier'] for r in json.load(open('rt.json'))['runtimes'] if 'iOS' in r['name'] and r['isAvailable']][-1])")
SDK=$(xcrun --sdk iphonesimulator --show-sdk-path); A=$(uname -m)
mkdir -p Demo.app
cat > a.swift <<'S'
import UIKit
import CoreLocation
@main class D: UIResponder, UIApplicationDelegate, CLLocationManagerDelegate {
    var window: UIWindow?; let m = CLLocationManager()
    func application(_ a: UIApplication, didFinishLaunchingWithOptions o: [UIApplication.LaunchOptionsKey: Any]?) -> Bool {
        window = UIWindow(frame: UIScreen.main.bounds); let v = UIViewController(); v.view.backgroundColor = .systemBackground
        window!.rootViewController = v; window!.makeKeyAndVisible(); m.delegate = self
        let s = ProcessInfo.processInfo.arguments
        DispatchQueue.main.asyncAfter(deadline: .now() + 1) {
            if s.contains("first") { self.m.requestWhenInUseAuthorization() }
            if s.contains("second") { self.m.requestAlwaysAuthorization() }
            if s.contains("settings") { UIApplication.shared.open(URL(string: UIApplication.openSettingsURLString)!) }
        }
        return true
    }
}
S
xcrun --sdk iphonesimulator swiftc -parse-as-library -target $A-apple-ios17.0-simulator -sdk $SDK a.swift -o Demo.app/Demo
python3 - <<'P'
import plistlib
plistlib.dump({'CFBundleIdentifier':'com.example.demo','CFBundleExecutable':'Demo','CFBundleName':'Demo','CFBundleDisplayName':'Demo','CFBundlePackageType':'APPL','CFBundleVersion':'1','CFBundleShortVersionString':'1.0','MinimumOSVersion':'17.0','UILaunchScreen':{},'CFBundleSupportedPlatforms':['iPhoneSimulator'],'NSLocationWhenInUseUsageDescription':'…','NSLocationAlwaysAndWhenInUseUsageDescription':'…','UIBackgroundModes':['location']},open('Demo.app/Info.plist','wb'))
P
codesign -s - --force Demo.app
for l in zh-Hans:zh_CN en:en_US fr:fr_FR fr-CA:fr_CA; do
  g=${l%%:*}; n=${l##*:}
  U=$(xcrun simctl create x-$g "iPhone 16" $RT || xcrun simctl create x-$g "iPhone 17" $RT)
  xcrun simctl boot $U; xcrun simctl bootstatus $U >/dev/null
  xcrun simctl spawn $U defaults write -g AppleLanguages -array $g; xcrun simctl spawn $U defaults write -g AppleLocale $n
  xcrun simctl shutdown $U; xcrun simctl boot $U; xcrun simctl bootstatus $U >/dev/null
  xcrun simctl install $U Demo.app
  xcrun simctl launch $U com.example.demo first; sleep 12; xcrun simctl io $U screenshot out/$g-1first.png
  xcrun simctl terminate $U com.example.demo
  xcrun simctl privacy $U grant location com.example.demo; sleep 2
  xcrun simctl launch $U com.example.demo second; sleep 10; xcrun simctl io $U screenshot out/$g-2second.png
  xcrun simctl terminate $U com.example.demo
  xcrun simctl openurl $U "App-prefs:Privacy&path=LOCATION/com.example.demo"; sleep 10; xcrun simctl io $U screenshot out/$g-3settings.png
  xcrun simctl launch $U com.example.demo settings; sleep 8; xcrun simctl io $U screenshot out/$g-4app.png
  xcrun simctl shutdown $U
done
