SET NOCOUNT ON;
SET XACT_ABORT ON;
SET LOCK_TIMEOUT 5000;

DECLARE @Lote INT = 50;
DECLARE @Actualizados INT = 1;
DECLARE @Total INT = 0;
DECLARE @Hoy DATE = CAST(GETDATE() AS DATE);

BEGIN TRY

    WHILE @Actualizados > 0
    BEGIN
        BEGIN TRANSACTION;

        UPDATE TOP (@Lote) c
        SET FechaVencimiento = NULL,
            Estado = 'LIMPIADA',
            UpdatedAt = SYSDATETIME()
        FROM dbo.CtaInversion c
        WHERE c.Estado = 'VENCIDA'
          AND c.FechaVencimiento IS NOT NULL
          AND c.FechaVencimiento < @Hoy;

        SET @Actualizados = @@ROWCOUNT;

        COMMIT TRANSACTION;

        IF @Actualizados > 0
        BEGIN
            SET @Total = @Total + @Actualizados;

            PRINT CONCAT(
                'Registros actualizados: ',
                @Total
            );

            WAITFOR DELAY '00:00:01';
        END
    END

    PRINT CONCAT('Proceso finalizado. Total registros actualizados: ', @Total);

END TRY
BEGIN CATCH

    IF XACT_STATE() <> 0
        ROLLBACK TRANSACTION;

    PRINT CONCAT(
        'Error durante la actualización: ',
        ERROR_MESSAGE()
    );

    THROW;

END CATCH;
GO