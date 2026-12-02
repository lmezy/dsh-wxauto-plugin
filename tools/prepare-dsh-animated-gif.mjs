import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';

const [file] = process.argv.slice(2);
if (!file) throw new Error('Usage: node tools/prepare-dsh-animated-gif.mjs /path/to/dsh-attachment-local/lib/index.js');
const source = readFileSync(file, 'utf8');
const expected = 'cd39685581b4573a453c6126f8ce73da0bf1257c378827ebb431d6d4064f7662';
if (createHash('sha256').update(source).digest('hex') !== expected) {
  throw new Error('Unsupported attachment runtime. This patch targets the verified DSH 0.2.1-rc.3 build.');
}

const before = 'async function normalizeImage(data, detected, policy) {';
const after = `async function normalizeImage(data, detected, policy) {
	if (detected.mediaType === "image/gif" && detected.animated) {
		const limit = 16000000;
		try {
			const sharp = requireSharp();
			const input = sharp(data, { animated: true, failOn: "error", limitInputPixels: limit });
			const metadata = await input.metadata();
			const frames = metadata.pages ?? 1;
			if (frames < 2 || frames > 128 || metadata.pageHeight !== detected.height ||
				detected.width * detected.height * frames > limit ||
				detected.width * detected.height > policy.maxPixels ||
				Math.max(detected.width, detected.height) > Math.min(policy.maxDimension, 768) ||
				data.byteLength > Math.min(policy.maxBytes, 2000000)) {
				throw new AttachmentError("Animated GIF exceeds the safe passthrough limits.", "IMAGE_TOO_LARGE");
			}
			await input.raw().toBuffer();
			return { data, mediaType: "image/gif", width: detected.width, height: detected.height };
		} catch (error) {
			if (error instanceof AttachmentError) throw error;
			throw new AttachmentError("Animated GIF could not be fully decoded.", "INVALID_IMAGE", { cause: error });
		}
	}`;
const routeAnchor = '	const encodedVersion = await encodeFirstWithinLimit(encodingLadder(pipeline(attachment, target), hasAlpha), target.maxBytes);';
const routeGuard = '	if (attachment.ref.mediaType === "image/gif") throw new AttachmentError("Animated GIF exceeds the model request budget.", "IMAGE_TOO_LARGE");';
if (!source.includes(before) || !source.includes(routeAnchor)) throw new Error('GIF patch anchors not found');
process.stdout.write(source.replace(before, after).replace(routeAnchor, routeGuard + '\n' + routeAnchor));
