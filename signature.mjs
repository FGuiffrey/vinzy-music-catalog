// Only the public verification key is distributed. No private key files.
import { createHash, createPrivateKey, createPublicKey, generateKeyPairSync, sign, verify } from 'node:crypto'
import { readFileSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'
import { gunzipSync } from 'node:zlib'
import assert from 'node:assert/strict'

const expected = Buffer.from('wl7iSh/7/BPHNg46xeMpkm8vvvWSLaERapg1oDE2vaw=', 'base64')
const [mode, folder] = process.argv.slice(2)
const publicKey = createPublicKey({
  format: 'jwk', key: { kty: 'OKP', crv: 'Ed25519', x: expected.toString('base64url') }
})
const input = readFileSync(join(folder, 'manifest.json'))
const signature = join(folder, 'manifest.sig')
assert(input.length <= 4096)

function checkPayload() {
  const info = JSON.parse(input)
  assert.equal(info.format, 1)
  assert.equal(info.asset, 'years.v1.gz')
  const archive = readFileSync(join(folder, info.asset))
  const check = (bytes, meta) => {
    assert.equal(bytes.length, meta.bytes)
    assert.equal(createHash('sha256').update(bytes).digest('hex'), meta.sha256)
  }
  check(archive, info.compressed)
  check(gunzipSync(archive, { maxOutputLength: 16 * 1024 ** 2 + 5 }), info.index)
}

function validate(key, proof) {
  assert.equal(proof.length, 64)
  assert(verify(null, input, key, proof))
  const altered = Buffer.from(input)
  altered[0] ^= 1
  assert(!verify(null, altered, key, proof))
  checkPayload()
}

if (mode === 'verify') {
  validate(publicKey, readFileSync(signature))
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
    assert.equal(mode, 'sign')
    assert.equal(process.env.GITHUB_REF, 'refs/heads/main')
    assert.equal(process.env.GITHUB_EVENT_NAME, 'workflow_dispatch')
    const privateKey = createPrivateKey(process.env.CATALOG_SIGNING_KEY)
    delete process.env.CATALOG_SIGNING_KEY
    assert.equal(privateKey.asymmetricKeyType, 'ed25519')
    const proof = sign(null, input, privateKey)
    validate(publicKey, proof)
    writeFileSync(signature, proof, {flag: 'wx'})
  }
}
