import { packager } from '@electron/packager';

const staging = process.env.SAY_PILOT_STAGING;
const out = process.env.SAY_PILOT_OUT;
const platform = process.env.SAY_PILOT_PLATFORM || process.platform;
const arch = process.env.SAY_PILOT_ARCH || process.arch;
const extraResource = process.env.SAY_PILOT_EXTRA_RESOURCE;
const electronVersion = process.env.SAY_PILOT_ELECTRON_VERSION || '44.3.0';

if (!staging || !out) {
  throw new Error('缺少 SAY_PILOT_STAGING 或 SAY_PILOT_OUT');
}

const options = {
  dir: staging,
  name: 'say-pilot',
  appVersion: '0.1.0',
  electronVersion,
  platform,
  arch,
  out,
  overwrite: true,
  asar: true,
  prune: true,
  appBundleId: 'com.saypilot.desktop',
  extendInfo: {
    LSUIElement: true,
    NSMicrophoneUsageDescription: 'say-pilot 需要使用麦克风接收语音指令。',
    NSAppleEventsUsageDescription: 'say-pilot 需要控制系统语音朗读回复。',
  },
};

if (extraResource) {
  options.extraResource = [extraResource];
}

const paths = await packager(options);
console.log(JSON.stringify(paths));
