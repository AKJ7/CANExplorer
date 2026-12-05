import QtQuick 2.15
import QtQuick.Controls 2.15
import QtQuick.Layouts 1.15
import CanExplorer 1.0

// The security manager: a password-protected key store with SecOC keys, TLS certificates for DoIP and the IPsec
// and MACsec associations that decrypt Ethernet captures. Secrets never reach QML: entries show metadata only.
Dialog {
    id: dialog
    readonly property var security: connectionManager.security
    // The kind of entry being added
    readonly property var purposes: [
        { value: "secoc", text: qsTr("SecOC key") },
        { value: "tls-client", text: qsTr("TLS client certificate") },
        { value: "tls-ca", text: qsTr("Trusted TLS certificates") },
        { value: "crl", text: qsTr("Revocation list") },
        { value: "ipsec", text: qsTr("IPsec ESP association") },
        { value: "macsec", text: qsTr("MACsec association") },
        { value: "seed-key", text: qsTr("Seed/key algorithm") },
        { value: "uds-auth-key", text: qsTr("UDS authentication key") },
        { value: "uds-sdt-key", text: qsTr("UDS secured data key") },
        { value: "pkcs11", text: qsTr("PKCS#11 token key") },
        { value: "key-server", text: qsTr("Key server") },
        { value: "oem-token", text: qsTr("OEM credentials") },
        { value: "she-key", text: qsTr("SHE key") },
    ]
    // How the OEM portal login is given: username & password, or a bearer access token
    readonly property bool oemBearer: oemAuthBox.currentIndex === 1
    // A PKCS#12 file (.p12/.pfx) holds the certificate with its key: no separate key file
    readonly property bool pkcs12: /\.(p12|pfx)$/i.test(certificateFile.toString())
    readonly property string serverAuth: ["token", "client-credentials", "device"][serverAuthBox.currentIndex]
    readonly property var trustedSets: security.entries.filter(entry => entry.purpose === "tls-ca").map(entry => entry.name)
    property string purpose: "secoc"
    property url certificateFile
    property url keyFile
    property url scriptFile
    property var selected: []  // Entry names chosen for export
    property string serverPanel: ""  // The key server whose offline or settings panel is open
    property string serverPanelKind: ""  // "offline" or "settings"

    title: qsTr("Security Manager")
    modal: true
    anchors.centerIn: Overlay.overlay
    standardButtons: Dialog.Close
    width: Math.min(680, (Overlay.overlay ? Overlay.overlay.width : 680) - 40)
    height: Math.min(implicitHeight, (Overlay.overlay ? Overlay.overlay.height : 800) - 40)

    function report(error) {
        statusLabel.text = error
        statusLabel.color = Theme.danger
    }

    function done(error, message) {
        if (error)
            report(error)
        else {
            statusLabel.text = message
            statusLabel.color = Theme.muted
        }
        return !error
    }

    function clearSecrets() {
        for (const field of [passwordField, repeatField, oldPasswordField, newPasswordField, newRepeatField,
                             nameField, secocKeyField, keyPasswordField, encryptionKeyField, integrityKeyField,
                             sakField, sciField, spiField, authKeyField, serverTokenField, clientSecretField,
                             pkcs11PinField, oemProviderField, oemField, oemUsernameField, oemPasswordField,
                             oemAccessTokenField, serverActionsField, serverRolesClaimField, sheKeyField])
            field.text = ""
        certificateFile = ""
        keyFile = ""
        scriptFile = ""
        unlockField.text = ""
        bundlePassphrase.text = ""
        bundleRepeat.text = ""
    }

    function addEntry() {
        const name = nameField.text
        let error = ""
        switch (purpose) {
        case "secoc":
            error = security.add_secoc_key(name, secocKeyField.text, scopeField.text,
                                           algorithmBox.currentIndex === 0 ? "" : algorithmBox.currentText)
            break
        case "tls-client":
            if (certificateFile.toString() === "" || (!pkcs12 && keyFile.toString() === ""))
                error = qsTr("Choose the certificate and its private key, or a PKCS#12 file")
            else if (pkcs12)
                error = security.add_tls_client(name, certificateFile, "", keyPasswordField.text)
            else
                error = security.add_tls_client(name, certificateFile, keyFile, keyPasswordField.text)
            break
        case "tls-ca":
            error = certificateFile.toString() === "" ? qsTr("Choose the certificate file")
                                                      : security.add_tls_ca(name, certificateFile)
            break
        case "crl":
            error = certificateFile.toString() === "" ? qsTr("Choose the revocation list file")
                                                      : security.add_crl(name, certificateFile)
            break
        case "ipsec":
            error = security.add_ipsec_sa(name, spiField.text, ahBox.checked ? "null" : encryptionBox.currentText,
                                          ahBox.checked ? "" : encryptionKeyField.text, integrityBox.currentText,
                                          integrityKeyField.text, ahBox.checked ? "ah" : "esp", esnBox.checked,
                                          parseInt(icvBox.currentText))
            break
        case "macsec":
            error = security.add_macsec_sa(name, sakField.text, sciField.text, xpnBox.checked ? ssciField.text : "",
                                           xpnBox.checked ? saltField.text : "")
            break
        case "seed-key":
            error = scriptFile.toString() === "" ? qsTr("Choose the Python file defining compute_key(level, seed)")
                                                 : security.add_seed_key(name, scriptFile)
            break
        case "uds-auth-key":
            error = security.add_auth_key(name, authKeyField.text, authMacBox.currentText)
            break
        case "uds-sdt-key":
            error = security.add_secured_data_key(name, authKeyField.text, authMacBox.currentText)
            break
        case "she-key":
            error = security.add_she_key(name, sheKeyField.text, sheSlotBox.currentIndex + 1, sheUidField.text,
                                         sheFlagsField.text)
            break
        case "key-server": {
            const trusted = serverTrustedBox.currentIndex > 0 ? serverTrustedBox.currentText : ""
            error = security.add_oauth_key_server(name, {
                url: serverUrlField.text, trusted: trusted, auth: serverAuth, token: serverTokenField.text,
                token_url: tokenUrlField.text, client_id: clientIdField.text, client_secret: clientSecretField.text,
                scope: scopeUrlField.text, device_url: deviceUrlField.text, timeout: serverTimeoutBox.value,
                retries: serverRetriesBox.value, actions: serverActionsField.text, roles_claim: serverRolesClaimField.text,
            })
            break
        }
        case "pkcs11":
            error = security.add_pkcs11_key(name, pkcs11ModuleField.text, pkcs11TokenField.text, pkcs11KeyField.text,
                                             pkcs11PinField.text)
            break
        case "oem-token":
            if (oemBearer)
                error = security.add_oem_credentials(name, oemProviderField.text, oemField.text, "", "",
                                                     oemAccessTokenField.text)
            else
                error = security.add_oem_credentials(name, oemProviderField.text, oemField.text,
                                                     oemUsernameField.text, oemPasswordField.text, "")
            break
        }
        if (done(error, qsTr("Added %1").arg(name)))
            clearSecrets()
    }

    onAboutToShow: {
        statusLabel.text = ""
        dialog.security.refresh()
    }
    onClosed: clearSecrets()

    ScrollView {
        anchors.fill: parent
        contentWidth: availableWidth
        clip: true

        ColumnLayout {
            width: parent.width
            spacing: Theme.spacing

            Label {
                text: qsTr("Keys and certificates for SecOC, DoIP over TLS, UDS authentication and seed/key access, and decrypting IPsec and MACsec in Ethernet captures. They are stored encrypted with your password.")
                color: Theme.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }

            // Create, unlock or lock
            RowLayout {
                visible: !dialog.security.exists
                spacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("New password") }
                TextField { id: passwordField; echoMode: TextInput.Password; Layout.fillWidth: true }
                Label { text: qsTr("Repeat") }
                TextField {
                    id: repeatField
                    echoMode: TextInput.Password
                    Layout.fillWidth: true
                    onAccepted: createButton.clicked()
                }
                Button {
                    id: createButton
                    text: qsTr("Create Key Store")
                    highlighted: true
                    onClicked: {
                        if (dialog.done(dialog.security.create(passwordField.text, repeatField.text),
                                        qsTr("Key store created")))
                            dialog.clearSecrets()
                    }
                }
            }
            RowLayout {
                visible: dialog.security.exists && !dialog.security.unlocked
                spacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Password") }
                TextField {
                    id: unlockField
                    echoMode: TextInput.Password
                    Layout.fillWidth: true
                    onAccepted: unlockButton.clicked()
                }
                CheckBox {
                    id: rememberBox
                    visible: dialog.security.keychain_available
                    text: qsTr("Remember")
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Keep the password in the operating system's keychain, so the key store unlocks when CANExplorer starts")
                }
                Button {
                    id: unlockButton
                    text: qsTr("Unlock")
                    highlighted: true
                    onClicked: {
                        const ok = dialog.done(dialog.security.unlock_and_remember(unlockField.text, rememberBox.checked), qsTr("Unlocked"))
                        unlockField.text = ""
                        if (!ok)
                            unlockField.forceActiveFocus()
                    }
                }
            }
            RowLayout {
                visible: dialog.security.unlocked
                spacing: 8
                Layout.fillWidth: true
                Label {
                    text: dialog.security.remembered
                        ? qsTr("Unlocked; the keychain keeps the password, so the store unlocks at start.")
                        : qsTr("Unlocked: the keys are in use until you lock the store or quit.")
                    color: Theme.success
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    wrapMode: Text.Wrap
                }
                Button {
                    text: qsTr("Forget Password")
                    visible: dialog.security.remembered
                    onClicked: { dialog.security.forget_password(); dialog.done("", qsTr("The keychain no longer keeps the password")) }
                }
                Button { text: qsTr("Change Password…"); onClicked: passwordRow.visible = !passwordRow.visible }
                Button { text: qsTr("Lock"); onClicked: { dialog.security.lock(); dialog.done("", qsTr("Locked")) } }
            }
            RowLayout {
                id: passwordRow
                visible: false
                spacing: 8
                Layout.fillWidth: true
                TextField { id: oldPasswordField; echoMode: TextInput.Password; placeholderText: qsTr("Current"); Layout.fillWidth: true }
                TextField { id: newPasswordField; echoMode: TextInput.Password; placeholderText: qsTr("New"); Layout.fillWidth: true }
                TextField { id: newRepeatField; echoMode: TextInput.Password; placeholderText: qsTr("Repeat new"); Layout.fillWidth: true }
                Button {
                    text: qsTr("Change")
                    onClicked: {
                        if (dialog.done(dialog.security.change_password(oldPasswordField.text, newPasswordField.text,
                                                                         newRepeatField.text), qsTr("Password changed"))) {
                            dialog.clearSecrets()
                            passwordRow.visible = false
                        }
                    }
                }
            }

            Label {
                id: statusLabel
                visible: text.length > 0
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }

            // Entries
            Label { text: qsTr("Entries"); font.bold: true; visible: dialog.security.exists }
            Label {
                visible: dialog.security.exists && dialog.security.entries.length === 0
                text: qsTr("No entries yet.")
                color: Theme.muted
            }
            Repeater {
                model: dialog.security.entries
                delegate: RowLayout {
                    required property var modelData
                    spacing: 8
                    Layout.fillWidth: true
                    CheckBox {
                        visible: dialog.security.unlocked
                        checked: dialog.selected.indexOf(modelData.name) >= 0
                        onToggled: dialog.selected = checked ? dialog.selected.concat([modelData.name])
                                                             : dialog.selected.filter(name => name !== modelData.name)
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("Select to export")
                    }
                    Label { text: modelData.kind; color: Theme.muted; Layout.preferredWidth: 170; elide: Text.ElideRight }
                    Label { text: modelData.name; font.bold: true; Layout.preferredWidth: 140; elide: Text.ElideRight }
                    Label {
                        text: modelData.details
                        color: modelData.expired ? Theme.danger : Theme.text
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        ToolTip.visible: detailsHover.hovered && truncated
                        ToolTip.text: modelData.details
                        HoverHandler { id: detailsHover }
                    }
                    Button {
                        text: qsTr("Remove")
                        flat: true
                        onClicked: dialog.done(dialog.security.remove(modelData.name), qsTr("Removed %1").arg(modelData.name))
                    }
                }
            }

            // Moving entries to another computer: a bundle encrypted with its own passphrase
            RowLayout {
                visible: dialog.security.unlocked
                spacing: 8
                Layout.fillWidth: true
                Button {
                    text: dialog.selected.length > 0 ? qsTr("Export %1…").arg(dialog.selected.length) : qsTr("Export…")
                    enabled: dialog.selected.length > 0
                    onClicked: { bundleRow.importing = false; bundleRow.visible = true }
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Write the selected entries to a file encrypted with a passphrase of its own, for another computer or a colleague")
                }
                Button { text: qsTr("Import…"); onClicked: { bundleRow.importing = true; bundleRow.visible = true } }
                Item { Layout.fillWidth: true }
                Button { text: qsTr("Create Test Certificates…"); onClicked: pkiGrid.visible = !pkiGrid.visible }
            }
            RowLayout {
                id: bundleRow
                property bool importing: false
                visible: false
                spacing: 8
                Layout.fillWidth: true
                TextField { id: bundlePassphrase; echoMode: TextInput.Password; placeholderText: qsTr("Passphrase"); Layout.fillWidth: true }
                TextField {
                    id: bundleRepeat
                    visible: !bundleRow.importing
                    echoMode: TextInput.Password
                    placeholderText: qsTr("Repeat")
                    Layout.fillWidth: true
                }
                CheckBox { id: replaceBox; visible: bundleRow.importing; text: qsTr("Replace existing") }
                Button {
                    text: bundleRow.importing ? qsTr("Choose File and Import") : qsTr("Choose File and Export")
                    highlighted: true
                    onClicked: bundleRow.importing ? importChooser.open() : exportChooser.open()
                }
            }

            // A test PKI: a CA with a tester and an ECU certificate
            GridLayout {
                id: pkiGrid
                visible: false
                columns: 4
                columnSpacing: 8
                rowSpacing: 6
                Layout.fillWidth: true
                Label { text: qsTr("Name") }
                TextField { id: pkiPrefix; text: "Test"; Layout.fillWidth: true }
                Label { text: qsTr("Key type") }
                ComboBox { id: pkiKeyType; model: dialog.security.test_key_types; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                Label { text: qsTr("Valid for (days)") }
                TextField { id: pkiDays; text: "365"; validator: IntValidator { bottom: 1; top: 36500 } Layout.fillWidth: true }
                Label { text: qsTr("ECU addresses") }
                TextField {
                    id: pkiAddresses
                    text: "127.0.0.1"
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("IP addresses or host names of the ECU certificate (subject alternative names), separated by commas")
                }
                Label {
                    text: qsTr("Adds '<name> CA' (trusted certificates), '<name> tester' and '<name> ECU' (certificates with their keys) — for benches and simulators, not for vehicles.")
                    color: Theme.muted
                    wrapMode: Text.Wrap
                    Layout.columnSpan: 3
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
                Button {
                    text: qsTr("Create")
                    highlighted: true
                    onClicked: {
                        if (dialog.done(dialog.security.create_test_pki({
                            prefix: pkiPrefix.text, key_type: pkiKeyType.currentText, days: pkiDays.text,
                            addresses: pkiAddresses.text,
                        }), qsTr("Created the test certificates")))
                            pkiGrid.visible = false
                    }
                }
            }

            // Crack seed/key
            Label { text: qsTr("Crack seed/key"); font.bold: true; visible: dialog.security.exists }
            Label {
                visible: dialog.security.exists
                text: qsTr("Paste hex seed:key pairs (one per line, e.g. AABBCCDD:11223344) and crack the algorithm.")
                color: Theme.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            ColumnLayout {
                visible: dialog.security.exists
                spacing: 6
                Layout.fillWidth: true

                ScrollView {
                    Layout.fillWidth: true
                    Layout.preferredHeight: 100
                    TextArea {
                        id: crackInput
                        placeholderText: qsTr("AABBCCDD:11223344\nEEFF0011:55667788\n...")
                        font.family: "monospace"
                        font.pixelSize: 12
                        wrapMode: TextArea.Wrap
                    }
                }
                RowLayout {
                    spacing: 8
                    Button {
                        text: qsTr("Crack")
                        enabled: crackInput.text.trim().length > 0
                        highlighted: true
                        onClicked: {
                            crackResult.text = ""
                            const json = dialog.security.crack_seed_key(crackInput.text)
                            try {
                                const result = JSON.parse(json)
                                if (result.error) {
                                    crackResult.text = result.error
                                    crackResult.color = Theme.danger
                                } else {
                                    crackResult.text = result.summary
                                    crackResult.color = Theme.text
                                }
                            } catch (e) {
                                crackResult.text = json
                                crackResult.color = Theme.danger
                            }
                        }
                    }
                    Label {
                        text: qsTr("Tests identity, XOR, ADD, rotation, shuffle, GF(2) linear, per-byte lookup, AES KDF and LFSR hypotheses")
                        color: Theme.muted
                        font.pixelSize: 11
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                }
                Label {
                    id: crackResult
                    visible: text.length > 0
                    wrapMode: Text.Wrap
                    font.family: "monospace"
                    font.pixelSize: 12
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
            }

            // Adding an entry
            Label { text: qsTr("Add"); font.bold: true; visible: dialog.security.unlocked }
            GridLayout {
                visible: dialog.security.unlocked
                columns: 2
                columnSpacing: 8
                rowSpacing: 6
                Layout.fillWidth: true

                Label { text: qsTr("Kind") }
                ComboBox {
                    id: purposeBox
                    model: dialog.purposes
                    textRole: "text"
                    valueRole: "value"
                    currentIndex: dialog.purposes.findIndex(item => item.value === dialog.purpose)
                    Layout.preferredWidth: 240
                    onActivated: dialog.purpose = currentValue
                }
                Label { text: qsTr("Name") }
                TextField { id: nameField; placeholderText: qsTr("e.g. Powertrain SecOC"); Layout.fillWidth: true }

                // SecOC
                Label { text: qsTr("Key"); visible: dialog.purpose === "secoc" }
                TextField {
                    id: secocKeyField
                    visible: dialog.purpose === "secoc"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("hex, e.g. 000102030405060708090A0B0C0D0E0F")
                    font.family: "monospace"
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Used for"); visible: dialog.purpose === "secoc" }
                TextField {
                    id: scopeField
                    visible: dialog.purpose === "secoc"
                    text: "*"
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("* for every secured PDU, or PDU names and Data IDs separated by commas (e.g. EngineData, 0x12). A key named for a PDU wins over one for its Data ID, which wins over *")
                }
                Label { text: qsTr("Algorithm"); visible: dialog.purpose === "secoc" }
                ComboBox {
                    id: algorithmBox
                    visible: dialog.purpose === "secoc"
                    model: [qsTr("As named in the ARXML")].concat(dialog.security.secoc_algorithms)
                    Layout.preferredWidth: 240
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("ARXML names containing CMAC are CMAC/AES, HMAC with SHA256 is HMAC-SHA-256. Choose one here for PDUs whose algorithm name is not recognised")
                }

                // TLS
                Label {
                    text: dialog.purpose === "crl" ? qsTr("Revocation list") : qsTr("Certificate")
                    visible: dialog.purpose === "tls-client" || dialog.purpose === "tls-ca" || dialog.purpose === "crl"
                }
                RowLayout {
                    visible: dialog.purpose === "tls-client" || dialog.purpose === "tls-ca" || dialog.purpose === "crl"
                    Layout.fillWidth: true
                    Button { text: qsTr("Choose…"); onClicked: certificateChooser.open() }
                    Label {
                        text: dialog.certificateFile.toString() ? decodeURIComponent(dialog.certificateFile.toString().replace(/^file:\/\//, "")) : qsTr("PEM file")
                        color: dialog.certificateFile.toString() ? Theme.text : Theme.muted
                        elide: Text.ElideMiddle
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                }
                Label { text: qsTr("Private key"); visible: dialog.purpose === "tls-client" && !dialog.pkcs12 }
                RowLayout {
                    visible: dialog.purpose === "tls-client" && !dialog.pkcs12
                    Layout.fillWidth: true
                    Button { text: qsTr("Choose…"); onClicked: keyChooser.open() }
                    Label {
                        text: dialog.keyFile.toString() ? decodeURIComponent(dialog.keyFile.toString().replace(/^file:\/\//, "")) : qsTr("PEM file")
                        color: dialog.keyFile.toString() ? Theme.text : Theme.muted
                        elide: Text.ElideMiddle
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                    }
                }
                Label { text: dialog.pkcs12 ? qsTr("File password") : qsTr("Key password"); visible: dialog.purpose === "tls-client" }
                TextField {
                    id: keyPasswordField
                    visible: dialog.purpose === "tls-client"
                    echoMode: TextInput.Password
                    placeholderText: dialog.pkcs12 ? qsTr("the password of the PKCS#12 file") : qsTr("if the private key file is encrypted")
                    Layout.fillWidth: true
                }

                // IPsec
                Label { text: qsTr("SPI"); visible: dialog.purpose === "ipsec" }
                TextField {
                    id: spiField
                    visible: dialog.purpose === "ipsec"
                    placeholderText: qsTr("hex, e.g. 0x00001000")
                    font.family: "monospace"
                    Layout.preferredWidth: 220
                }
                Label { text: qsTr("Protocol"); visible: dialog.purpose === "ipsec" }
                RowLayout {
                    visible: dialog.purpose === "ipsec"
                    Layout.fillWidth: true
                    CheckBox {
                        id: ahBox
                        text: qsTr("AH (authentication only)")
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("An Authentication Header association (RFC 4302) instead of ESP: verified and removed, nothing to decrypt")
                    }
                    CheckBox {
                        id: esnBox
                        text: qsTr("Extended sequence numbers")
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("The SA uses 64-bit sequence numbers (ESN); their high half is not sent and is recovered from the order of the packets")
                    }
                }
                Label { text: qsTr("Encryption"); visible: dialog.purpose === "ipsec" && !ahBox.checked }
                RowLayout {
                    visible: dialog.purpose === "ipsec" && !ahBox.checked
                    Layout.fillWidth: true
                    ComboBox { id: encryptionBox; model: dialog.security.esp_encryptions; Layout.preferredWidth: 120 }
                    ComboBox {
                        id: icvBox
                        visible: encryptionBox.currentText === "aes-gcm"
                        model: ["16", "12", "8"]
                        Layout.preferredWidth: 70
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("Length of the AES-GCM ICV in bytes")
                    }
                    TextField {
                        id: encryptionKeyField
                        visible: encryptionBox.currentText !== "null"
                        echoMode: TextInput.Password
                        placeholderText: encryptionBox.currentText === "aes-gcm" ? qsTr("key and 4-byte salt, hex") : qsTr("key, hex")
                        font.family: "monospace"
                        Layout.fillWidth: true
                    }
                }
                Label { text: qsTr("Integrity"); visible: dialog.purpose === "ipsec" }
                RowLayout {
                    visible: dialog.purpose === "ipsec"
                    Layout.fillWidth: true
                    ComboBox { id: integrityBox; model: dialog.security.esp_integrities; Layout.preferredWidth: 160 }
                    TextField {
                        id: integrityKeyField
                        visible: integrityBox.currentText !== "none"
                        echoMode: TextInput.Password
                        placeholderText: qsTr("key, hex")
                        font.family: "monospace"
                        Layout.fillWidth: true
                    }
                }

                // MACsec
                Label { text: qsTr("SAK"); visible: dialog.purpose === "macsec" }
                TextField {
                    id: sakField
                    visible: dialog.purpose === "macsec"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("16 bytes (GCM-AES-128) or 32 (GCM-AES-256), hex")
                    font.family: "monospace"
                    Layout.fillWidth: true
                }
                Label { text: qsTr("SCI"); visible: dialog.purpose === "macsec" }
                TextField {
                    id: sciField
                    visible: dialog.purpose === "macsec"
                    placeholderText: qsTr("optional: MAC address and port, e.g. 0011223344550001")
                    font.family: "monospace"
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Leave empty to try this key on every secure channel. Needed for frames that carry no SCI and do not come from an end station")
                }
                Label { text: qsTr("XPN"); visible: dialog.purpose === "macsec" }
                RowLayout {
                    visible: dialog.purpose === "macsec"
                    Layout.fillWidth: true
                    CheckBox {
                        id: xpnBox
                        text: qsTr("Extended packet numbers")
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("GCM-AES-XPN-128/256 (IEEE 802.1AEbw): enter the short SCI and the 12-byte salt, e.g. from ip macsec")
                    }
                    TextField {
                        id: ssciField
                        visible: xpnBox.checked
                        placeholderText: qsTr("SSCI, 8 hex digits")
                        font.family: "monospace"
                        Layout.preferredWidth: 150
                    }
                    TextField {
                        id: saltField
                        visible: xpnBox.checked
                        placeholderText: qsTr("salt, 12 bytes hex")
                        font.family: "monospace"
                        Layout.fillWidth: true
                    }
                }

                // Seed/key
                Label { text: qsTr("Script"); visible: dialog.purpose === "seed-key" }
                RowLayout {
                    visible: dialog.purpose === "seed-key"
                    Layout.fillWidth: true
                    Button { text: qsTr("Choose…"); onClicked: scriptChooser.open() }
                    Label {
                        text: dialog.scriptFile.toString() ? decodeURIComponent(dialog.scriptFile.toString().replace(/^file:\/\//, "")) : qsTr("Python file defining compute_key(level, seed)")
                        color: dialog.scriptFile.toString() ? Theme.text : Theme.muted
                        elide: Text.ElideMiddle
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        ToolTip.visible: scriptHover.hovered
                        ToolTip.text: qsTr("The script is stored encrypted; the Diagnostics and GMLAN views can use it for security access without the file")
                        HoverHandler { id: scriptHover }
                    }
                }

                // UDS authentication by challenge-response, and secured data transmission (0x84): a shared key and a MAC
                Label { text: qsTr("Key"); visible: dialog.purpose === "uds-auth-key" || dialog.purpose === "uds-sdt-key" }
                RowLayout {
                    visible: dialog.purpose === "uds-auth-key" || dialog.purpose === "uds-sdt-key"
                    Layout.fillWidth: true
                    TextField {
                        id: authKeyField
                        echoMode: TextInput.Password
                        placeholderText: qsTr("hex, the key shared with the ECUs")
                        font.family: "monospace"
                        Layout.fillWidth: true
                    }
                    ComboBox {
                        id: authMacBox
                        model: dialog.security.auth_key_macs
                        Layout.preferredWidth: 140
                        ToolTip.visible: hovered
                        ToolTip.text: dialog.purpose === "uds-sdt-key"
                            ? qsTr("The signature of a secured message is this MAC over the message (CANExplorer's reference scheme: the standard leaves the algorithm to the manufacturer)")
                            : qsTr("The proof of ownership is this MAC over the ECU's challenge (a choice: the standard leaves it to the manufacturer)")
                    }
                }

                // SHE key
                Label { text: qsTr("Key"); visible: dialog.purpose === "she-key" }
                TextField {
                    id: sheKeyField
                    visible: dialog.purpose === "she-key"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("16 bytes in hex, kept encrypted")
                    font.family: "monospace"
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Slot"); visible: dialog.purpose === "she-key" }
                ComboBox {
                    id: sheSlotBox
                    visible: dialog.purpose === "she-key"
                    model: ["MASTER_ECU_KEY", "BOOT_MAC_KEY", "BOOT_MAC", "KEY_1", "KEY_2", "KEY_3", "KEY_4", "KEY_5",
                            "KEY_6", "KEY_7", "KEY_8", "KEY_9", "KEY_10", "RAM_KEY"]
                    currentIndex: 3
                    Layout.preferredWidth: 200
                }
                Label { text: qsTr("UID"); visible: dialog.purpose === "she-key" }
                TextField {
                    id: sheUidField
                    visible: dialog.purpose === "she-key"
                    placeholderText: qsTr("the ECU's 120-bit UID in hex; empty for the wildcard")
                    font.family: "monospace"
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Flags"); visible: dialog.purpose === "she-key" }
                TextField {
                    id: sheFlagsField
                    visible: dialog.purpose === "she-key"
                    text: "0x00"
                    Layout.preferredWidth: 100
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("WRITE_PROTECTION 0x10, BOOT_PROTECTION 0x08, DEBUGGER_PROTECTION 0x04, KEY_USAGE 0x02 (CMAC), WILDCARD 0x01 (no wildcard updates). Write protection is permanent.")
                }

                // Key server
                Label { text: qsTr("URL"); visible: dialog.purpose === "key-server" }
                TextField {
                    id: serverUrlField
                    visible: dialog.purpose === "key-server"
                    placeholderText: qsTr("https://keys.example.com/api")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Authentication"); visible: dialog.purpose === "key-server" }
                ComboBox {
                    id: serverAuthBox
                    visible: dialog.purpose === "key-server"
                    model: [qsTr("Bearer token"), qsTr("OAuth: client credentials"), qsTr("OAuth: sign in on the web")]
                    Layout.preferredWidth: 280
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("A static token, or OAuth 2.0 tokens from your identity provider: with this computer's own client ID and secret, or by signing in with your account (device sign-in) — the refresh token is kept encrypted")
                }
                Label { text: qsTr("Token"); visible: dialog.purpose === "key-server" && dialog.serverAuth === "token" }
                TextField {
                    id: serverTokenField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth === "token"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("bearer token, kept encrypted (optional)")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Token endpoint"); visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token" }
                TextField {
                    id: tokenUrlField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token"
                    placeholderText: qsTr("https://login.example.com/oauth2/token")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Device endpoint"); visible: dialog.purpose === "key-server" && dialog.serverAuth === "device" }
                TextField {
                    id: deviceUrlField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth === "device"
                    placeholderText: qsTr("https://login.example.com/oauth2/devicecode")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Client ID"); visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token" }
                TextField {
                    id: clientIdField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token"
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Client secret"); visible: dialog.purpose === "key-server" && dialog.serverAuth === "client-credentials" }
                TextField {
                    id: clientSecretField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth === "client-credentials"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("kept encrypted")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Scope"); visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token" }
                TextField {
                    id: scopeUrlField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token"
                    placeholderText: qsTr("optional, e.g. keys.read")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Server certificate"); visible: dialog.purpose === "key-server" }
                ComboBox {
                    id: serverTrustedBox
                    visible: dialog.purpose === "key-server"
                    model: [qsTr("Checked against the system's certificates")].concat(dialog.trustedSets)
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Trusted certificates of the Security Manager to check the key server's HTTPS certificate against")
                }
                Label { text: qsTr("Requests"); visible: dialog.purpose === "key-server" }
                RowLayout {
                    visible: dialog.purpose === "key-server"
                    spacing: 8
                    SpinBox { id: serverTimeoutBox; from: 1; to: 120; value: 5; editable: true }
                    Label { text: qsTr("s timeout,") }
                    SpinBox { id: serverRetriesBox; from: 0; to: 10; value: 2; editable: true }
                    Label { text: qsTr("retries") }
                    ToolTip.visible: serverRequestsHover.hovered
                    ToolTip.text: qsTr("Each request may take this long; network errors, 5xx and 429 answers are retried with growing waits (Retry-After honoured). After repeated failures the server is not asked for 30 s and its offline tickets answer.")
                    HoverHandler { id: serverRequestsHover }
                }
                Label { text: qsTr("Action policy"); visible: dialog.purpose === "key-server" }
                TextField {
                    id: serverActionsField
                    visible: dialog.purpose === "key-server"
                    placeholderText: qsTr("optional, e.g. {\"flash\": [\"role:flash\"], \"0x2E\": [\"role:engineering\"]}")
                    font.family: "monospace"
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Which roles or scopes of your sign-in allow flash, coding, secoc-send, gateway-unlock or a UDS service (0x2E…). Actions not listed are not restricted. A guard against mistakes, not against a hostile user.")
                }
                Label { text: qsTr("Roles claim"); visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token" }
                TextField {
                    id: serverRolesClaimField
                    visible: dialog.purpose === "key-server" && dialog.serverAuth !== "token"
                    placeholderText: qsTr("roles (the token claim listing your roles)")
                    Layout.fillWidth: true
                }

                // PKCS#11 token
                Label { text: qsTr("Module"); visible: dialog.purpose === "pkcs11" }
                TextField {
                    id: pkcs11ModuleField
                    visible: dialog.purpose === "pkcs11"
                    placeholderText: qsTr("the vendor's PKCS#11 library, e.g. /usr/lib/opensc-pkcs11.so")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Token"); visible: dialog.purpose === "pkcs11" }
                TextField {
                    id: pkcs11TokenField
                    visible: dialog.purpose === "pkcs11"
                    placeholderText: qsTr("token label")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Key"); visible: dialog.purpose === "pkcs11" }
                TextField {
                    id: pkcs11KeyField
                    visible: dialog.purpose === "pkcs11"
                    placeholderText: qsTr("label of the private key and its certificate")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("PIN"); visible: dialog.purpose === "pkcs11" }
                TextField {
                    id: pkcs11PinField
                    visible: dialog.purpose === "pkcs11"
                    echoMode: TextInput.Password
                    placeholderText: qsTr("kept encrypted; the key never leaves the token")
                    Layout.fillWidth: true
                }

                // OEM right-to-repair portal credentials: the legitimate path through a security gateway
                Label { text: qsTr("Provider"); visible: dialog.purpose === "oem-token" }
                TextField {
                    id: oemProviderField
                    visible: dialog.purpose === "oem-token"
                    placeholderText: qsTr("the token provider that uses this login, e.g. a portal plug-in's name")
                    Layout.fillWidth: true
                    ToolTip.visible: hovered && dialog.security.oem_token_providers.length > 0
                    ToolTip.text: qsTr("Installed providers: %1").arg(dialog.security.oem_token_providers.join(", "))
                }
                Label { text: qsTr("Manufacturer"); visible: dialog.purpose === "oem-token" }
                TextField {
                    id: oemField
                    visible: dialog.purpose === "oem-token"
                    placeholderText: qsTr("the vehicle manufacturer (optional)")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Login"); visible: dialog.purpose === "oem-token" }
                ComboBox {
                    id: oemAuthBox
                    visible: dialog.purpose === "oem-token"
                    model: [qsTr("Username and password"), qsTr("Bearer access token")]
                    Layout.preferredWidth: 280
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("How the shop authenticates to the OEM portal; kept encrypted in the key store")
                }
                Label { text: qsTr("Username"); visible: dialog.purpose === "oem-token" && !dialog.oemBearer }
                TextField {
                    id: oemUsernameField
                    visible: dialog.purpose === "oem-token" && !dialog.oemBearer
                    placeholderText: qsTr("the shop's portal account")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Password"); visible: dialog.purpose === "oem-token" && !dialog.oemBearer }
                TextField {
                    id: oemPasswordField
                    visible: dialog.purpose === "oem-token" && !dialog.oemBearer
                    echoMode: TextInput.Password
                    placeholderText: qsTr("kept encrypted")
                    Layout.fillWidth: true
                }
                Label { text: qsTr("Access token"); visible: dialog.purpose === "oem-token" && dialog.oemBearer }
                TextField {
                    id: oemAccessTokenField
                    visible: dialog.purpose === "oem-token" && dialog.oemBearer
                    echoMode: TextInput.Password
                    placeholderText: qsTr("bearer token, kept encrypted")
                    Layout.fillWidth: true
                }

                Item { width: 1; height: 1 }
                Button { text: qsTr("Add"); highlighted: true; onClicked: dialog.addEntry() }
            }

            // Security profiles: plug-ins and key servers supplying keys, seed/key, certificates and signatures
            RowLayout {
                spacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Security profiles"); font.bold: true; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                Button {
                    text: qsTr("Load Profile…")
                    onClicked: profileChooser.open()
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("A Python file defining profile or create_profile(); it is executed, so load only profiles you trust")
                }
            }
            Label {
                visible: dialog.security.security_profiles.length === 0
                text: qsTr("None. A profile supplies SecOC keys, freshness values, seed/key, certificates and signatures — from a manufacturer's plug-in, or a key server added above, so the secrets need not be on this computer.")
                color: Theme.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Repeater {
                model: dialog.security.security_profiles
                delegate: RowLayout {
                    required property var modelData
                    readonly property bool keyServer: modelData.source.startsWith("key server ")
                    spacing: 8
                    Layout.fillWidth: true
                    Label { text: modelData.name; font.bold: true; Layout.preferredWidth: 140; elide: Text.ElideRight }
                    Label {
                        text: modelData.capabilities.join(", ") || qsTr("no capabilities")
                        color: modelData.capabilities.length > 0 ? Theme.text : Theme.warning
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        ToolTip.visible: profileHover.hovered
                        ToolTip.text: (modelData.description ? modelData.description + "\n" : "") + qsTr("From %1").arg(modelData.source)
                        HoverHandler { id: profileHover }
                    }
                    Label {
                        visible: modelData.device_sign_in
                        text: modelData.signed_in ? qsTr("signed in") : qsTr("not signed in")
                        color: modelData.signed_in ? Theme.success : Theme.warning
                    }
                    Label {
                        visible: keyServer && modelData.state === "open"
                        text: qsTr("unreachable")
                        color: Theme.warning
                        ToolTip.visible: unreachableHover.hovered
                        ToolTip.text: qsTr("The server failed repeatedly and is not asked for a while; its offline tickets answer meanwhile")
                        HoverHandler { id: unreachableHover }
                    }
                    Label {
                        visible: keyServer
                        text: modelData.offline_until ? qsTr("offline until %1").arg(modelData.offline_until.replace("T", " ").slice(0, 16))
                                                      : qsTr("no offline ticket")
                        color: modelData.offline_until ? Theme.text : Theme.muted
                    }
                    Button {
                        visible: keyServer
                        text: qsTr("Offline…")
                        flat: true
                        onClicked: { dialog.serverPanel = modelData.name; dialog.serverPanelKind = "offline" }
                        ToolTip.visible: hovered
                        ToolTip.text: qsTr("Prepare for offline use: fetch a ticket with what a job needs while you are online")
                    }
                    Button {
                        visible: keyServer
                        text: qsTr("Settings…")
                        flat: true
                        onClicked: {
                            const settings = dialog.security.key_server_settings[modelData.name] || {}
                            settingsTimeout.value = Number(settings.timeout || 5)
                            settingsRetries.value = Number(settings.retries || 2)
                            settingsActions.text = settings.actions || ""
                            settingsRolesClaim.text = settings.roles_claim || ""
                            dialog.serverPanel = modelData.name
                            dialog.serverPanelKind = "settings"
                        }
                    }
                    Button {
                        visible: modelData.device_sign_in
                        text: modelData.signed_in ? qsTr("Sign Out") : qsTr("Sign In…")
                        flat: modelData.signed_in
                        onClicked: modelData.signed_in ? dialog.security.sign_out(modelData.name)
                                                       : dialog.report(dialog.security.start_sign_in(modelData.name))
                    }
                    Button {
                        text: qsTr("Remove")
                        flat: true
                        visible: !keyServer && !modelData.source.startsWith("entry point ") && !modelData.source.startsWith("pkcs11 ")
                        onClicked: { dialog.security.remove_profile(modelData.name); dialog.done("", qsTr("Removed %1").arg(modelData.name)) }
                    }
                }
            }

            // Prepare a key server for offline use: the scope and lifetime of the ticket to fetch
            GridLayout {
                visible: dialog.serverPanelKind === "offline" && dialog.serverPanel !== ""
                columns: 2
                columnSpacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Offline use of %1").arg(dialog.serverPanel); font.bold: true; Layout.columnSpan: 2 }
                Label { text: qsTr("Vehicles (VIN)") }
                TextField { id: offlineVin; placeholderText: qsTr("optional, comma separated"); Layout.fillWidth: true }
                Label { text: qsTr("ECUs") }
                TextField { id: offlineEcu; placeholderText: qsTr("optional, comma separated"); Layout.fillWidth: true }
                Label { text: qsTr("SecOC PDUs") }
                TextField { id: offlinePdus; placeholderText: qsTr("optional, comma separated (all the server allows when empty)"); Layout.fillWidth: true }
                Label { text: qsTr("Capabilities") }
                TextField { id: offlineCapabilities; placeholderText: qsTr("optional: secoc_key, certificate, sign, prove_challenge"); Layout.fillWidth: true }
                Label { text: qsTr("Valid for") }
                ComboBox {
                    id: offlineDuration
                    textRole: "text"
                    valueRole: "value"
                    model: [
                        { value: "PT12H", text: qsTr("12 hours") }, { value: "P1D", text: qsTr("1 day") },
                        { value: "P3D", text: qsTr("3 days") }, { value: "P7D", text: qsTr("7 days") },
                    ]
                    currentIndex: 2
                }
                Item { width: 1; height: 1 }
                RowLayout {
                    spacing: 8
                    Button {
                        text: qsTr("Fetch Ticket")
                        highlighted: true
                        onClicked: {
                            const error = dialog.security.prepare_offline(dialog.serverPanel, {
                                vin: offlineVin.text, ecu: offlineEcu.text, pdus: offlinePdus.text,
                                capabilities: offlineCapabilities.text, valid_for: offlineDuration.currentValue,
                            })
                            if (error)
                                dialog.report(error)
                            else
                                dialog.serverPanel = ""
                        }
                    }
                    Button { text: qsTr("Cancel"); flat: true; onClicked: dialog.serverPanel = "" }
                }
            }

            // A key server's request settings and action policy
            GridLayout {
                visible: dialog.serverPanelKind === "settings" && dialog.serverPanel !== ""
                columns: 2
                columnSpacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Settings of %1").arg(dialog.serverPanel); font.bold: true; Layout.columnSpan: 2 }
                Label { text: qsTr("Requests") }
                RowLayout {
                    spacing: 8
                    SpinBox { id: settingsTimeout; from: 1; to: 120; value: 5; editable: true }
                    Label { text: qsTr("s timeout,") }
                    SpinBox { id: settingsRetries; from: 0; to: 10; value: 2; editable: true }
                    Label { text: qsTr("retries") }
                }
                Label { text: qsTr("Action policy") }
                TextField { id: settingsActions; font.family: "monospace"; placeholderText: qsTr("none: nothing restricted"); Layout.fillWidth: true }
                Label { text: qsTr("Roles claim") }
                TextField { id: settingsRolesClaim; placeholderText: qsTr("roles"); Layout.fillWidth: true }
                Item { width: 1; height: 1 }
                RowLayout {
                    spacing: 8
                    Button {
                        text: qsTr("Apply")
                        highlighted: true
                        onClicked: {
                            if (dialog.done(dialog.security.update_key_server(dialog.serverPanel, {
                                    timeout: settingsTimeout.value, retries: settingsRetries.value,
                                    actions: settingsActions.text, roles_claim: settingsRolesClaim.text,
                                }), qsTr("Settings of %1 changed").arg(dialog.serverPanel)))
                                dialog.serverPanel = ""
                        }
                    }
                    Button { text: qsTr("Cancel"); flat: true; onClicked: dialog.serverPanel = "" }
                }
            }

            // Fetching an offline ticket in the background
            RowLayout {
                readonly property var offline: dialog.security.offline
                visible: offline.server !== undefined
                spacing: 8
                Layout.fillWidth: true
                Label {
                    text: !parent.offline.server ? ""
                        : parent.offline.status === "fetching" ? qsTr("Fetching an offline ticket from %1…").arg(parent.offline.server)
                        : parent.offline.status === "done" ? qsTr("Ready for offline use with %1 until %2").arg(parent.offline.server)
                                                             .arg((parent.offline.valid_until || "").replace("T", " ").slice(0, 16))
                        : qsTr("No offline ticket from %1: %2").arg(parent.offline.server).arg(parent.offline.status)
                    color: parent.offline.status === "fetching" || parent.offline.status === "done" ? Theme.text : Theme.danger
                    wrapMode: Text.Wrap
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
                Button { text: qsTr("Dismiss"); flat: true; onClicked: dialog.security.dismiss_offline() }
            }

            // The action policy of the key servers: what the signed-in user may do now
            Repeater {
                model: dialog.security.policy
                delegate: RowLayout {
                    required property var modelData
                    spacing: 8
                    Layout.fillWidth: true
                    Label { text: modelData.action; font.family: "monospace"; Layout.preferredWidth: 120 }
                    Label {
                        text: modelData.allowed ? qsTr("allowed") : modelData.reason
                        color: modelData.allowed ? Theme.success : Theme.warning
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        ToolTip.visible: policyHover.hovered && !modelData.allowed
                        ToolTip.text: modelData.reason
                        HoverHandler { id: policyHover }
                    }
                }
            }

            // OAuth device sign-in in progress: the code to enter at the identity provider
            RowLayout {
                readonly property var signIn: dialog.security.sign_in
                visible: signIn.server !== undefined
                spacing: 8
                Layout.fillWidth: true
                Label {
                    text: !parent.signIn.server ? ""
                        : parent.signIn.status === "waiting"
                        ? qsTr("Sign in to %1: open <a href=\"%2\">%2</a> and enter the code <b>%3</b>")
                            .arg(parent.signIn.server).arg(parent.signIn.verification_uri_complete || parent.signIn.verification_uri)
                            .arg(parent.signIn.user_code)
                        : parent.signIn.status === "done" ? qsTr("Signed in to %1").arg(parent.signIn.server)
                        : qsTr("Sign-in to %1 failed: %2").arg(parent.signIn.server).arg(parent.signIn.status)
                    textFormat: Text.StyledText
                    color: parent.signIn.status === "waiting" || parent.signIn.status === "done" ? Theme.text : Theme.danger
                    wrapMode: Text.Wrap
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                    onLinkActivated: link => Qt.openUrlExternally(link)
                }
                Button {
                    text: parent.signIn.status === "waiting" ? qsTr("Cancel") : qsTr("Dismiss")
                    onClicked: dialog.security.cancel_sign_in()
                }
            }

            // SecOC freshness values
            Label { text: qsTr("SecOC freshness values"); font.bold: true }
            RowLayout {
                spacing: 8
                Layout.fillWidth: true
                Label {
                    text: dialog.security.freshness_mode === "script"
                          ? qsTr("From %1").arg(dialog.security.freshness_script)
                          : dialog.security.freshness_mode === "trip-reset" && dialog.security.trip_reset_masters
                          ? qsTr("AUTOSAR trip/reset counters, one FV master per sender: %1").arg(dialog.security.trip_reset_masters)
                          : dialog.security.freshness_mode === "trip-reset"
                          ? qsTr("AUTOSAR trip/reset counters, synchronised by %1").arg(dialog.security.trip_reset.sync_pdu || qsTr("(no synchronisation message)"))
                          : dialog.security.freshness_mode === "complete"
                          ? qsTr("AUTOSAR complete freshness value: trip counter | message counter, sent in full")
                          : qsTr("Counters: the high bits continue from the last verified frame of each PDU")
                    color: Theme.muted
                    wrapMode: Text.Wrap
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
                Button { text: qsTr("Script…"); onClicked: freshnessChooser.open() }
                Button {
                    text: qsTr("Trip/Reset…")
                    onClicked: tripResetGrid.visible = !tripResetGrid.visible
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Freshness values from a trip counter, a reset counter and a message counter, synchronised by a TripResetSyncMsg (AUTOSAR SecOC, Annex A)")
                }
                Button {
                    text: qsTr("Complete…")
                    onClicked: completeGrid.visible = !completeGrid.visible
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Trip counter and message counter sent in full, no synchronisation message (AUTOSAR SecOC, Annex A §11.5)")
                }
                Button {
                    text: qsTr("Per PDU…")
                    onClicked: perPduGrid.visible = !perPduGrid.visible
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Give some PDUs their own freshness manager, e.g. one a security add-on supplies")
                }
                Button {
                    text: qsTr("Counters")
                    visible: dialog.security.freshness_mode !== "counter"
                    onClicked: dialog.done(dialog.security.set_freshness_script(""), qsTr("Using counters"))
                }
            }
            GridLayout {
                id: tripResetGrid
                visible: false
                columns: 4
                columnSpacing: 8
                rowSpacing: 6
                Layout.fillWidth: true
                Label { text: qsTr("Trip counter (bits)") }
                TextField { id: tripBits; text: String(dialog.security.trip_reset.trip_bits); validator: IntValidator { bottom: 1; top: 24 } Layout.fillWidth: true }
                Label { text: qsTr("Reset counter (bits)") }
                TextField { id: resetBits; text: String(dialog.security.trip_reset.reset_bits); validator: IntValidator { bottom: 1; top: 24 } Layout.fillWidth: true }
                Label { text: qsTr("Message counter (bits)") }
                TextField { id: messageBits; text: String(dialog.security.trip_reset.message_bits); validator: IntValidator { bottom: 1; top: 48 } Layout.fillWidth: true }
                Label { text: qsTr("Reset flag (bits)") }
                TextField { id: flagBits; text: String(dialog.security.trip_reset.flag_bits); validator: IntValidator { bottom: 0; top: 2 } Layout.fillWidth: true }
                Label { text: qsTr("Sync message") }
                TextField {
                    id: syncPdu
                    text: dialog.security.trip_reset.sync_pdu
                    placeholderText: qsTr("secured PDU name, e.g. TripResetSyncMsg")
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("The secured PDU of the database carrying the trip and reset counters (trip counter | reset counter | authenticator)")
                }
                Label { text: qsTr("Clear acceptance window") }
                TextField { id: clearWindow; text: String(dialog.security.trip_reset.clear_acceptance_window); validator: IntValidator { bottom: 0 } Layout.fillWidth: true }
                Label { text: qsTr("FV masters") }
                TextField {
                    id: mastersField
                    text: dialog.security.trip_reset_masters
                    placeholderText: qsTr("optional: SyncMsgA: Pdu1, Pdu2; SyncMsgB: Pdu3")
                    Layout.columnSpan: 3
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Multi FV management master method: each sender is the master of its own PDUs and sends its own synchronisation message. Empty: one master (the sync message above).")
                }
                Item { Layout.columnSpan: 3; width: 1; height: 1 }
                Button {
                    text: qsTr("Use")
                    highlighted: true
                    onClicked: {
                        if (dialog.done(dialog.security.set_trip_reset({
                            trip_bits: tripBits.text, reset_bits: resetBits.text, message_bits: messageBits.text,
                            flag_bits: flagBits.text, sync_pdu: syncPdu.text, clear_acceptance_window: clearWindow.text,
                            masters: mastersField.text,
                        }), qsTr("Using the AUTOSAR trip/reset counters")))
                            tripResetGrid.visible = false
                    }
                }
            }
            GridLayout {
                id: completeGrid
                visible: false
                columns: 4
                columnSpacing: 8
                rowSpacing: 6
                Layout.fillWidth: true
                Label { text: qsTr("Trip counter (bits)") }
                TextField { id: completeTripBits; text: String(dialog.security.complete_freshness.trip_bits); validator: IntValidator { bottom: 1; top: 24 } Layout.fillWidth: true }
                Label { text: qsTr("Message counter (bits)") }
                TextField { id: completeMessageBits; text: String(dialog.security.complete_freshness.message_bits); validator: IntValidator { bottom: 1; top: 48 } Layout.fillWidth: true }
                Label { text: qsTr("Clear acceptance window") }
                TextField { id: completeClearWindow; text: String(dialog.security.complete_freshness.clear_acceptance_window); validator: IntValidator { bottom: 0 } Layout.fillWidth: true }
                Label { text: qsTr("Out of sequence") }
                ComboBox {
                    id: outOfSequenceBox
                    textRole: "text"
                    valueRole: "value"
                    model: [
                        { value: "", text: qsTr("refused") },
                        { value: "list", text: qsTr("list of received values") },
                        { value: "window", text: qsTr("tolerance window") },
                    ]
                    currentIndex: Math.max(0, ["", "list", "window"].indexOf(dialog.security.complete_freshness.out_of_sequence))
                    Layout.fillWidth: true
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("For frames arriving out of order (e.g. several Ethernet paths): accept older values not received yet, within the list of the last received values or a tolerance window")
                }
                Label { text: qsTr("List size") }
                TextField { id: listSize; text: String(dialog.security.complete_freshness.list_size); validator: IntValidator { bottom: 1; top: 255 } Layout.fillWidth: true }
                Label { text: qsTr("Tolerance window") }
                TextField { id: toleranceWindow; text: String(dialog.security.complete_freshness.tolerance_window); validator: IntValidator { bottom: 0; top: 255 } Layout.fillWidth: true }
                Item { Layout.columnSpan: 3; width: 1; height: 1 }
                Button {
                    text: qsTr("Use")
                    highlighted: true
                    onClicked: {
                        if (dialog.done(dialog.security.set_complete_freshness({
                            trip_bits: completeTripBits.text, message_bits: completeMessageBits.text,
                            clear_acceptance_window: completeClearWindow.text, out_of_sequence: outOfSequenceBox.currentValue,
                            list_size: listSize.text, tolerance_window: toleranceWindow.text,
                        }), qsTr("Using the AUTOSAR complete freshness value")))
                            completeGrid.visible = false
                    }
                }
            }
            ColumnLayout {
                id: perPduGrid
                visible: false
                spacing: 6
                Layout.fillWidth: true
                Label {
                    text: qsTr("One line per PDU: PDU = manager. Managers: %1").arg(dialog.security.freshness_managers.join(", "))
                    color: Theme.muted
                    wrapMode: Text.Wrap
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
                TextArea {
                    id: assignmentsField
                    text: dialog.security.freshness_assignments
                    placeholderText: qsTr("SecuredStatus = trip-reset")
                    font.family: "monospace"
                    Layout.fillWidth: true
                    Layout.preferredHeight: 70
                }
                Button {
                    text: qsTr("Use")
                    highlighted: true
                    onClicked: {
                        if (dialog.done(dialog.security.set_freshness_assignments(assignmentsField.text),
                                        qsTr("Freshness managers per PDU set")))
                            perPduGrid.visible = false
                    }
                }
            }

            // Security add-ons: installed packages with manufacturer-specific security
            RowLayout {
                spacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Security add-ons"); font.bold: true; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                CheckBox {
                    text: qsTr("Signed only")
                    checked: dialog.security.require_signed_addons
                    onToggled: dialog.security.set_require_signed_addons(checked)
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Load only add-ons signed by a trusted signer. This is about provenance, not a sandbox: an add-on runs with your permissions.")
                }
                Button { text: qsTr("Trust Signer…"); onClicked: signerChooser.open() }
            }
            Label {
                visible: dialog.security.security_addons.length === 0
                text: qsTr("None installed. A manufacturer's add-on package (entry point can_explorer.security_addons) brings its keys, algorithms, freshness managers and portal access.")
                color: Theme.muted
                wrapMode: Text.Wrap
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
            Repeater {
                model: dialog.security.security_addons
                delegate: RowLayout {
                    required property var modelData
                    spacing: 8
                    Layout.fillWidth: true
                    Label { text: modelData.name; font.bold: true; Layout.preferredWidth: 140; elide: Text.ElideRight }
                    Label {
                        text: modelData.refused ? modelData.refused
                            : qsTr("%1 %2 · API %3 · %4").arg(modelData.vendor).arg(modelData.version)
                                .arg(modelData.api_version).arg(modelData.capabilities.join(", "))
                        color: modelData.refused ? Theme.danger : Theme.text
                        elide: Text.ElideRight
                        Layout.fillWidth: true
                        Layout.maximumWidth: Infinity
                        ToolTip.visible: addonHover.hovered
                        ToolTip.text: qsTr("From %1 %2, installed by %3").arg(modelData.distribution || qsTr("an unknown package"))
                            .arg(modelData.distribution_version || "").arg(modelData.installer || qsTr("an unknown installer"))
                            + (modelData.signature_detail ? "\n" + modelData.signature_detail : "")
                        HoverHandler { id: addonHover }
                    }
                    Label {
                        text: modelData.signature === "signed" ? qsTr("signed by %1").arg(modelData.signature_detail)
                            : modelData.signature === "unsigned" ? qsTr("unsigned")
                            : modelData.signature === "not checked" ? qsTr("signature not checked")
                            : qsTr("signature %1").arg(modelData.signature)
                        color: modelData.signature === "signed" ? Theme.success
                            : modelData.signature === "invalid" || modelData.signature === "untrusted" ? Theme.danger : Theme.muted
                    }
                }
            }

            // Audit log: what the security manager was used for, chained with an HMAC
            Label { text: qsTr("Audit log"); font.bold: true }
            RowLayout {
                spacing: 8
                Layout.fillWidth: true
                Label {
                    id: auditStatus
                    text: qsTr("%1 recent records").arg(dialog.security.audit_records.length)
                    color: Theme.muted
                    wrapMode: Text.Wrap
                    Layout.fillWidth: true
                    Layout.maximumWidth: Infinity
                }
                Button {
                    text: qsTr("Verify")
                    onClicked: auditStatus.text = dialog.security.verify_audit()
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("Check that no record was changed, removed or reordered (needs the key store unlocked)")
                }
                Button { text: qsTr("Export…"); onClicked: auditChooser.open() }
            }
            RowLayout {
                spacing: 8
                Layout.fillWidth: true
                Label { text: qsTr("Signed report") }
                ComboBox {
                    id: reportSigner
                    model: dialog.security.entries.filter(entry => entry.purpose === "tls-client").map(entry => entry.name)
                    Layout.preferredWidth: 180
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("The client certificate whose key signs the report")
                }
                ComboBox { id: reportScheme; model: dialog.security.report_schemes; Layout.preferredWidth: 150 }
                Button {
                    text: qsTr("Write report…")
                    enabled: reportSigner.count > 0 && dialog.security.unlocked
                    onClicked: reportChooser.open()
                    ToolTip.visible: hovered
                    ToolTip.text: qsTr("A signed report of this session for ISO/SAE 21434 or UN R155 evidence: the audit log with its chain check and the security events of all views, as JSON (the signed evidence) and a readable HTML view. Evidence from the tool, not a certification")
                }
            }
            Repeater {
                model: dialog.security.audit_records.slice(0, 8)
                delegate: RowLayout {
                    required property var modelData
                    spacing: 8
                    Layout.fillWidth: true
                    Label { text: modelData.time.replace("T", " ").slice(0, 19); font.family: "monospace"; font.pixelSize: 11; color: Theme.muted }
                    Label { text: modelData.action; font.pixelSize: 11; color: modelData.signed ? Theme.text : Theme.warning; Layout.preferredWidth: 200; elide: Text.ElideRight }
                    Label { text: modelData.details; font.pixelSize: 11; color: Theme.muted; elide: Text.ElideRight; Layout.fillWidth: true; Layout.maximumWidth: Infinity }
                }
            }

            Label {
                text: qsTr("Stored in %1").arg(dialog.security.path)
                color: Theme.muted
                font.pixelSize: 11
                elide: Text.ElideMiddle
                Layout.fillWidth: true
                Layout.maximumWidth: Infinity
            }
        }
    }

    FileChooser {
        id: certificateChooser
        title: qsTr("Certificate")
        nameFilters: [qsTr("Certificates and revocation lists (*.pem *.crt *.cer *.crl *.der *.p12 *.pfx)"), qsTr("All files (*)")]
        onAccepted: dialog.certificateFile = selectedFile
    }
    FileChooser {
        id: keyChooser
        title: qsTr("Private key")
        nameFilters: [qsTr("PEM private keys (*.pem *.key)"), qsTr("All files (*)")]
        onAccepted: dialog.keyFile = selectedFile
    }
    FileChooser {
        id: scriptChooser
        title: qsTr("Seed/key algorithm")
        nameFilters: [qsTr("Python files (*.py)")]
        onAccepted: dialog.scriptFile = selectedFile
    }
    FileChooser {
        id: reportChooser
        title: qsTr("Write a signed security report")
        fileMode: FileChooser.SaveFile
        defaultSuffix: "json"
        nameFilters: [qsTr("Security reports (*.json)")]
        onAccepted: auditStatus.text = dialog.security.export_report(selectedFile, reportSigner.currentText, reportScheme.currentText)
    }
    FileChooser {
        id: auditChooser
        title: qsTr("Export the audit log")
        fileMode: FileChooser.SaveFile
        defaultSuffix: "jsonl"
        nameFilters: [qsTr("JSON lines (*.jsonl)")]
        onAccepted: auditStatus.text = dialog.security.export_audit(selectedFile)
    }
    FileChooser {
        id: exportChooser
        title: qsTr("Export key store entries")
        fileMode: FileChooser.SaveFile
        defaultSuffix: "ckb"
        nameFilters: [qsTr("CANExplorer key bundles (*.ckb)")]
        onAccepted: {
            if (dialog.done(dialog.security.export_entries(selectedFile, dialog.selected, bundlePassphrase.text, bundleRepeat.text),
                            qsTr("Exported %1 entries").arg(dialog.selected.length))) {
                bundlePassphrase.text = ""
                bundleRepeat.text = ""
                bundleRow.visible = false
            }
        }
    }
    FileChooser {
        id: importChooser
        title: qsTr("Import key store entries")
        nameFilters: [qsTr("CANExplorer key bundles (*.ckb)"), qsTr("All files (*)")]
        onAccepted: {
            const result = dialog.security.import_entries(selectedFile, bundlePassphrase.text, replaceBox.checked)
            const message = qsTr("Imported %1").arg(result.imported.join(", ") || qsTr("nothing"))
                + (result.skipped.length > 0 ? "; " + qsTr("kept the existing %1").arg(result.skipped.join(", ")) : "")
            if (dialog.done(result.error, message)) {
                bundlePassphrase.text = ""
                bundleRow.visible = false
            }
        }
    }
    FileChooser {
        id: profileChooser
        title: qsTr("Security profile")
        nameFilters: [qsTr("Python files (*.py)")]
        onAccepted: dialog.done(dialog.security.load_profile(selectedFile), qsTr("Loaded the security profile"))
    }
    FileChooser {
        id: signerChooser
        title: qsTr("Add-on signer key")
        nameFilters: [qsTr("PEM public keys and certificates (*.pem *.crt *.pub)"), qsTr("All files (*)")]
        onAccepted: {
            const name = selectedFile.toString().split("/").pop().replace(/\.[^.]*$/, "")
            dialog.done(dialog.security.add_addon_signer(name, selectedFile), qsTr("Trusted %1 to sign add-ons").arg(name))
        }
    }
    FileChooser {
        id: freshnessChooser
        title: qsTr("Freshness value script")
        nameFilters: [qsTr("Python files (*.py)")]
        onAccepted: dialog.done(dialog.security.set_freshness_script(selectedFile), qsTr("Freshness values from the script"))
    }
}
