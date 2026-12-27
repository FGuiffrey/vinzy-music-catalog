// Only the public verification key is distributed. No private key files.
import { createHash, createPrivateKey, createPublicKey, generateKeyPairSync, sign, verify } from 'node:crypto'
import { readFileSync, statSync, writeFileSync } from 'node:fs'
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
  if (mode !== 'sign-monthly') checkPayload()
  if (mode === 'test') {
    const pair = generateKeyPairSync('ed25519')
    const proof = sign(null, input, pair.privateKey)
    validate(pair.publicKey, proof)
    assert(!verify(null, input, publicKey, proof))
  } else {
    assert.equal(process.env.GITHUB_REF, 'refs/heads/main')
    const manifest = JSON.parse(input)
    if (mode === 'sign-monthly') {
      assert.equal(process.env.GITHUB_EVENT_NAME, 'schedule')
      assert.equal(process.env.CATALOG_MODE, 'publish')
      assert.equal(process.env.GITHUB_WORKFLOW_REF,
        'FGuiffrey/vinzy-music-catalog/.github/workflows/monthly.yml@refs/heads/main')
      assert.equal(createHash('sha256').update(input).digest('hex'), process.env.EXPECTED_MANIFEST)
      assert.match(manifest.date, /^[0-9]{8}$/)
      assert(manifest.date.slice(0, 6) > '202612')
    } else {
      assert.equal(mode, 'sign')
      assert.equal(process.env.GITHUB_EVENT_NAME, 'push')
      assert.equal(process.env.GITHUB_ACTOR_ID, '22646126')
      assert.equal(process.env.GITHUB_WORKFLOW_REF,
        'FGuiffrey/vinzy-music-catalog/.github/workflows/first-release.yml@refs/heads/main')
      assert.equal(manifest.date, '20261201')
      assert.equal(manifest.index.sha256, '8d7ac798a1375c0aa959f149ed43542517f071adcd5211db306072a69f63f02b')
    }
    const privateKey = createPrivateKey(process.env.CATALOG_SIGNING_KEY)
    delete process.env.CATALOG_SIGNING_KEY
    assert.equal(privateKey.asymmetricKeyType, 'ed25519')
    const proof = sign(null, input, privateKey)
    verifyManifest(publicKey, proof)
    writeFileSync(signature, proof, {flag: 'wx'})
  }
}
