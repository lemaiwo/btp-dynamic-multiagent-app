module.exports = function (config) {
    config.set({
        frameworks: ["ui5"],
        ui5: {
            configPath: "ui5-local.yaml",
            testpage: "webapp/test/testsuite.qunit.html"
        },
        // A fixed desktop window, as ui5-admin's: at headless Chrome's
        // 800x600 default the FlexibleColumnLayout would show one column and
        // what fits in a toolbar would depend on the machine's fonts. The
        // phone journey sets the device itself.
        browsers: ["ChromeHeadlessDesktop"],
        customLaunchers: {
            ChromeHeadlessDesktop: {
                base: "ChromeHeadless",
                flags: ["--window-size=1440,900"]
            }
        },
        singleRun: true,
        reporters: ["progress"]
    });
};
