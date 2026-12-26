// Only the public verification key is distributed. No private key files.
import { createHash, createPublicKey, generateKeyPairSync, sign, verify } from 'node:crypto'
import { readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import { gunzipSync } from 'node:zlib'
import assert from 'node:assert/strict'

const expected = Buffer.from('wl7iSh/7/BPHNg46xeMpkm8vvvWSLaERapg1oDE2vaw=', 'base64')
const [mode, folder] = process.argv.slice(2)
const publicKey = createPublicKey({
  format: 'jwk', key: { kty: 'OKP', crv: 'Ed25519', x: expected.toString('base64url') }
})
function readBounded(path, limit) {
  const size = statSync(path).size
  assert(size > 0 && size <= limit)
  return readFileSync(path)
}
const input = readBounded(join(folder, 'manifest.json'), 4096)
const signature = join(folder, 'manifest.sig')

function checkPayload() {
  const info = JSON.parse(input)
  assert.equal(info.format, 1)
  assert.equal(info.asset, 'years.v1.gz')
  const archive = readBounded(join(folder, info.asset), 32 * 1024 ** 2)
  const check = (bytes, meta) => {
    assert.equal(bytes.length, meta.bytes)
    assert.equal(createHash('sha256').update(bytes).digest('hex'), meta.sha256)
  }
  check(archive, info.compressed)
  check(gunzipSync(archive, { maxOutputLength: 16 * 1024 ** 2 + 5 }), info.index)
}

function verifyManifest(key, proof) {
  assert.equal(proof.length, 64)
  assert(verify(null, input, key, proof))
  const altered = Buffer.from(input)
  altered[0] ^= 1
  assert(!verify(null, altered, key, proof))
}

function validate(key, proof) {
  verifyManifest(key, proof)
  checkPayload()
}

if (mode === 'verify') {
  validate(publicKey, readBounded(signature, 64))
} else if (mode === 'verify-manifest') {
  verifyManifest(publicKey, readBounded(signature, 64))
} else if (mode === 'check-payload') {
  checkPayload()
} else {
  assert.equal(process.env.GITHUB_ACTIONS, 'true')
  assert.equal(process.env.GITHUB_REPOSITORY, 'FGuiffrey/vinzy-music-catalog')
  checkPayload()
  if (mode === 'test') {
    const pair = generateKeyPairSync('ed25519')
    const proof = sign(null, input, pair.privateKey)
    validate(pair.publicKey, proof)
    assert(!verify(null, input, publicKey, proof))
  } else {
    assert.fail('Unsupported test mode')
  }
}
