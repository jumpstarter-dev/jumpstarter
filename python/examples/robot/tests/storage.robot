*** Settings ***
Documentation       Flash an image through the storage mux. A local path is
...                 uploaded to the exporter for you.

Library             OperatingSystem
Resource            ../client.resource


*** Test Cases ***
Flash Image And Boot
    ${image}=    Set Variable    ${OUTPUT DIR}/image.bin
    Create Binary File    ${image}    ${{bytes(65536)}}
    Power Off
    Storage Host
    Storage Flash    ${image}
    Storage Dut
    Power On
